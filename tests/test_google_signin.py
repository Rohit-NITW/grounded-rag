import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from google.auth import crypt, jwt

from grounded.api import create_app
from grounded.config import Settings


class GoogleSignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "local test issuer")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                .sign(key, hashes.SHA256()))
        cls.keys = json.dumps({"test": cert.public_bytes(serialization.Encoding.PEM).decode()}).encode()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        cls.signer = crypt.RSASigner.from_string(pem, key_id="test")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client_id = "grounded-test.apps.googleusercontent.com"
        self.origin = "https://research.example"
        self.app = create_app(Settings(_env_file=None, data_dir=Path(tmp.name), provider="demo",
                                       public_origin=self.origin, google_client_id=self.client_id))
        # Keep the real verifier and signing algorithm; replace only the HTTP certificate fetch.
        transport = patch("google.auth.transport.requests.Request.__call__",
                          return_value=SimpleNamespace(status=200, data=self.keys))
        transport.start()
        self.addCleanup(transport.stop)

    def device(self):
        client = TestClient(self.app, base_url=self.origin, headers={"X-Grounded-Request": "1"})
        self.addCleanup(client.close)
        return client

    def token(self, client, subject="account-A", **overrides):
        nonce = client.post("/api/auth/google/challenge").json()["nonce"]
        now = int(time.time())
        claims = dict(sub=subject, email="example@gmail.com", nonce=nonce, email_verified=True,
                      iss="https://accounts.google.com", aud=self.client_id, iat=now, exp=now + 600)
        claims.update(overrides)
        return {"credential": jwt.encode(self.signer, claims).decode()}

    def test_same_user_across_devices_and_private_documents(self):
        phone, laptop, visitor = self.device(), self.device(), self.device()
        for client, subject in ((phone, "account-A"), (laptop, "account-A"), (visitor, "account-B")):
            self.assertEqual(client.post("/api/auth/google", json=self.token(client, subject)).status_code, 200)
        upload = phone.post("/api/documents", files={"file": ("notes.txt", b"The assembly mascot is the purple otter.")})
        self.assertEqual(upload.status_code, 201)
        identifier = upload.json()["document_id"]
        self.assertEqual(laptop.get("/api/documents").json()["documents"][0]["id"], identifier)
        self.assertEqual(visitor.get("/api/documents").json()["documents"], [])
        query = {"document_ids": [identifier], "question": "What is the assembly mascot?"}
        self.assertIn("purple otter", laptop.post("/api/ask", json=query).json()["answer"])
        for path in ("/api/search", "/api/ask"):
            self.assertEqual(visitor.post(path, json=query).json()["sources"], [])
        self.assertEqual(visitor.delete("/api/documents/" + identifier).status_code, 404)

    def test_validation_and_browser_binding(self):
        a, b = self.device(), self.device()
        for changes in ({"aud":"another-client"}, {"iss":"another-issuer"}, {"exp":1},
                        {"nonce":"wrong"}, {"email_verified":False}, {"azp":"another-client"}):
            self.assertEqual(a.post("/api/auth/google", json=self.token(a, **changes)).status_code, 401)
        b.post("/api/auth/google/challenge")
        token = self.token(a)
        self.assertEqual(b.post("/api/auth/google", json=token).status_code, 401)
        self.assertEqual(a.post("/api/auth/google", json=token).status_code, 200)
        self.assertEqual(a.post("/api/auth/google", json=token).status_code, 401)
