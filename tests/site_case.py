from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SESSION_SECRET", "test-only-secret-test-only-secret-1234")

from fastapi.testclient import TestClient

from app import captcha, db, main

PASSWORD = "pass-word-1"
RECOVERY = "口令-足够-长的"


class SiteCase(unittest.TestCase):
    """每个用例都用全新的临时库，不碰 data/app.db。"""

    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._old_file = db._DB_FILE
        db._DB_FILE = Path(self._folder.name) / "test.db"
        db.init_db()

    def tearDown(self) -> None:
        db._DB_FILE = self._old_file
        self._folder.cleanup()

    def client(self, ip: str = "203.0.113.1") -> TestClient:
        return TestClient(main.app, client=(ip, 50000), follow_redirects=False)

    def register(self, client: TestClient, name: str, **extra):
        token = captcha.new_token()
        data = {
            "username": name,
            "password": PASSWORD,
            "recovery": RECOVERY,
            "captcha_id": token,
            "captcha_text": captcha.answer(token),
            **extra,
        }
        return client.post("/me/register", data=data)

    def login(self, client: TestClient, name: str, password: str = PASSWORD, next: str = "/"):
        return client.post("/me/login", data={"username": name, "password": password, "next": next})

    def sql(self, sql: str, *args) -> None:
        conn = db.connect()
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def rows(self, sql: str, *args) -> list:
        conn = db.connect()
        found = conn.execute(sql, args).fetchall()
        conn.close()
        return found
