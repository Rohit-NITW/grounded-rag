"""Local account registry and expiring, revocable browser sessions."""
import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException
from pydantic import Field, SecretStr, field_validator

from .models import StrictModel

SESSION_SECONDS = 7 * 86400


class Credentials(StrictModel):
    username: str = Field(pattern=r"^[a-zA-Z0-9_-]{3,40}$")
    password: SecretStr

    @field_validator("password")
    @classmethod
    def check_length(cls, value: SecretStr):
        if not 12 <= len(value.get_secret_value()) <= 128:
            raise ValueError("Use a password between 12 and 128 characters")
        return value


def password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=64 * 1024**2)


def session_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class Accounts:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "accounts.sqlite3"
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                    salt BLOB NOT NULL, verifier BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS google_identities (
                    subject TEXT PRIMARY KEY, user_id TEXT UNIQUE NOT NULL REFERENCES users(id),
                    email TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS google_challenges (
                    browser_hash BLOB PRIMARY KEY, nonce TEXT NOT NULL, expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS google_expiry ON google_challenges(expires);
                CREATE TABLE IF NOT EXISTS sessions (
                    digest BLOB PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                    expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_expiry ON sessions(expires);
                CREATE TABLE IF NOT EXISTS limits (
                    bucket TEXT PRIMARY KEY, expires INTEGER NOT NULL, used INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS limit_expiry ON limits(expires);
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def limit(self, bucket: str, maximum: int, seconds: int):
        now = int(time.time())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM limits WHERE expires <= ?", (now,))
            row = db.execute("SELECT used, expires FROM limits WHERE bucket=?", (bucket,)).fetchone()
            if row and row["used"] >= maximum:
                raise HTTPException(429, "Too many requests. Try again later.",
                                    headers={"Retry-After": str(max(1, row["expires"] - now))})
            db.execute("""INSERT INTO limits VALUES (?, ?, 1) ON CONFLICT(bucket)
                          DO UPDATE SET used=used+1""", (bucket, now + seconds))

    def authenticate(self, credentials: Credentials, *, register: bool, previous: str = ""):
        name = credentials.username.lower()
        password = credentials.password.get_secret_value()
        with self.connection() as db:
            user = db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
            salt = secrets.token_bytes(16) if register or user is None else user["salt"]
            verifier = password_hash(password, salt)
            if register:
                user_id = secrets.token_hex(16)
                try:
                    db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (user_id, name, salt, verifier))
                except sqlite3.IntegrityError:
                    raise HTTPException(409, "Choose another username") from None
            else:
                if user is None or not hmac.compare_digest(verifier, user["verifier"]):
                    raise HTTPException(401, "Incorrect username or password")
                user_id = user["id"]
            return self.new_session(db, user_id, previous), {"id": user_id, "username": name}

    @staticmethod
    def new_session(db, user_id, previous):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires <= ? OR digest = ?", (now, session_hash(previous)))
        db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (session_hash(token), user_id, now + SESSION_SECONDS))
        return token

    def google_challenge(self):
        browser = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.connection() as db:
            db.execute("DELETE FROM google_challenges WHERE expires <= ?", (now,))
            db.execute("INSERT INTO google_challenges VALUES (?, ?, ?)", (session_hash(browser), nonce, now + 600))
        return browser, nonce

    def google_login(self, subject, email, nonce, browser, previous):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            used = db.execute("""DELETE FROM google_challenges WHERE browser_hash=? AND nonce=?
                                 AND expires>?""", (session_hash(browser), nonce, int(time.time())))
            if used.rowcount != 1:
                raise HTTPException(401, "Sign-in expired. Reload and try again.")
            row = db.execute("SELECT user_id FROM google_identities WHERE subject=?", (subject,)).fetchone()
            if row is None:
                user_id = secrets.token_hex(16)
                # The colon keeps this name outside the password registration/login namespace.
                db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (user_id, "google:" + user_id, b"", b""))
                db.execute("INSERT INTO google_identities VALUES (?, ?, ?)", (subject, user_id, email))
            else:
                user_id = row["user_id"]
                db.execute("UPDATE google_identities SET email=? WHERE subject=?", (email, subject))
            return self.new_session(db, user_id, previous), {"id": user_id, "username": email}

    def user(self, token: str):
        if len(token) != 43:
            return None
        with self.connection() as db:
            row = db.execute("""SELECT users.id, COALESCE(g.email, users.username) AS username
                                FROM sessions JOIN users ON users.id=sessions.user_id
                                LEFT JOIN google_identities g ON g.user_id=users.id WHERE digest=? AND expires>?""",
                             (session_hash(token), int(time.time()))).fetchone()
            return dict(row) if row else None

    def revoke(self, token: str):
        with self.connection() as db:
            db.execute("DELETE FROM sessions WHERE digest=?", (session_hash(token),))
