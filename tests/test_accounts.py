import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import ValidationError

from grounded.api import create_app
from grounded.config import Settings
from grounded.service import RAGService


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(_env_file=None, provider="demo", data_dir=Path(self.tmp.name),
                                 public_origin="https://grounded.example")
        self.app = create_app(self.settings)
        self.a = self.client()
        self.b = self.client()
        self.password = "a disposable account passphrase"

    def client(self, app=None):
        client = TestClient(app or self.app, base_url=self.settings.public_origin,
                            headers={"X-Grounded-Request": "1"})
        self.addCleanup(client.close)
        return client

    def signup(self, client, name):
        response = client.post("/api/auth/register", json={"username": name, "password": self.password})
        self.assertEqual(response.status_code, 201, response.text)
        return response

    def upload(self, client, contents):
        res = client.post("/api/documents", files={"file": ("notes.md", contents)})
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()

    def test_two_accounts_have_independent_libraries(self):
        legacy = RAGService(self.settings)
        legacy.ingest("legacy.txt", b"Old unowned documents must stay private.")
        self.signup(self.a, "Alice")
        self.signup(self.b, "Bob")
        for client in (self.a, self.b):
            self.assertEqual(client.get("/api/documents").json()["documents"], [])
        contents = b"The lighthouse mascot is a purple otter."
        item = self.upload(self.a, contents)
        doc_id = item["document_id"]
        other = self.upload(self.b, b"The lighthouse mascot is a silver fox.")
        for path in ("/api/search", "/api/ask"):
            for ids in ([], [doc_id], [doc_id, other["document_id"]]):
                response = self.b.post(path, json={"question": "What is the lighthouse mascot?", "document_ids": ids})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("purple otter", response.text)
                self.assertEqual({s["document_id"] for s in response.json()["sources"]},
                                 set() if ids == [doc_id] else {other["document_id"]})
        self.assertEqual(self.b.delete("/api/documents/" + doc_id).status_code, 404)
        self.assertFalse(self.upload(self.b, contents)["duplicate"])
        self.assertTrue(self.upload(self.a, contents)["duplicate"])
        self.assertEqual(self.b.delete("/api/documents/" + doc_id).status_code, 200)
        self.assertEqual([d["id"] for d in self.a.get("/api/documents").json()["documents"]], [doc_id])
        restarted = self.client(create_app(self.settings))
        restarted.cookies.update(self.a.cookies)
        self.assertEqual(restarted.get("/api/documents").json()["documents"][0]["id"], doc_id)

    def test_sessions_and_browser_protections(self):
        signed = self.signup(self.a, "Reader")
        for flag in ("__Host-grounded=", "HttpOnly", "Secure", "SameSite=strict", "Path=/"):
            self.assertIn(flag, signed.headers["set-cookie"])
        old = self.a.cookies.get("__Host-grounded")
        self.assertEqual(self.a.post("/api/auth/logout", headers={"Origin": "https://elsewhere.example"}).status_code, 403)
        self.assertEqual(self.a.post("/api/auth/logout", headers={"X-Grounded-Request": ""}).status_code, 403)
        self.assertEqual(self.a.get("/api/documents", headers={"X-Grounded-Account": "another-account"}).status_code, 401)
        self.assertEqual(self.a.post("/api/auth/logout").status_code, 204)
        self.b.cookies.set("__Host-grounded", old)
        for method, path in (("get", "/api/documents"), ("post", "/api/documents"), ("post", "/api/search"),
                             ("post", "/api/ask"), ("delete", "/api/documents/example")):
            self.assertEqual(getattr(self.b, method)(path).status_code, 401)
        self.assertEqual(self.a.post("/api/auth/login", json={"username":"reader", "password":"the wrong password"}).status_code, 401)
        self.assertEqual(self.a.post("/api/auth/login", json={"username":"reader", "password":self.password}).status_code, 200)
        with sqlite3.connect(self.settings.data_dir / "accounts.sqlite3") as db:
            db.execute("UPDATE sessions SET expires=0")
        self.assertEqual(self.a.get("/api/documents").status_code, 401)

    def test_public_origin_and_limits(self):
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, public_origin="http://example.com")
        self.assertEqual(self.a.get("/health", headers={"Host":"unexpected.example"}).status_code, 400)
        invalid = self.a.post("/api/auth/register", json={"username":"*", "password":"sensitive"})
        self.assertNotIn("sensitive", invalid.text)
        credentials = {"username": "reader", "password": "unknown user password"}
        for _ in range(12):
            self.assertEqual(self.a.post("/api/auth/login", json=credentials).status_code, 401)
        self.assertEqual(self.a.post("/api/auth/login", json=credentials).status_code, 429)
