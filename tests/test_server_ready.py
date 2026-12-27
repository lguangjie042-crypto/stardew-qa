from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.site_case import SiteCase

from app import db, main
from scripts import backup_db, restore_db

ROOT = Path(__file__).resolve().parent.parent


class BackupTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = Path(self._folder.name) / "backups"
        self.sql("INSERT INTO users(username, password_hash, created_at) VALUES ('小麦', 'x', '2026-01-01')")

    def names(self) -> list[str]:
        conn = sqlite3.connect(db.db_file())
        found = [row[0] for row in conn.execute("SELECT username FROM users ORDER BY id")]
        conn.close()
        return found

    def test_backup_and_restore(self) -> None:
        # 网站开着、数据还在 -wal 里时也要备份到。
        live = db.connect()
        live.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('防风草', 'x', '2026-01-01')")
        live.commit()
        packed = backup_db.make_backup(db.db_file(), self.folder)
        live.close()
        self.assertEqual([path.name for path in self.folder.iterdir()], [packed.name])

        self.sql("DELETE FROM users WHERE username='小麦'")
        users, old = restore_db.restore(packed, db.db_file())
        self.assertEqual((users, self.names()), (2, ["小麦", "防风草"]))
        kept = sqlite3.connect(old)
        self.assertEqual(kept.execute("SELECT username FROM users").fetchall(), [("防风草",)])
        kept.close()

    def test_broken_backup_leaves_the_database_alone(self) -> None:
        packed = backup_db.make_backup(db.db_file(), self.folder)
        cut = self.folder / "cut.db.gz"
        cut.write_bytes(packed.read_bytes()[:-200])
        other = self.folder / "other.db.gz"
        other.write_bytes(gzip.compress(b"not a database" * 500))
        for bad in (cut, other):
            with self.subTest(bad.name):
                with self.assertRaises((backup_db.BackupError, OSError, EOFError)):
                    restore_db.restore(bad, db.db_file())
                self.assertEqual(self.names(), ["小麦"])
                self.assertFalse(list(db.db_file().parent.glob("*restor*")))

    def test_only_our_old_backups_are_removed(self) -> None:
        self.folder.mkdir()
        for day in range(1, 6):
            (self.folder / f"stardew-202601{day:02d}-041000.db.gz").write_bytes(b"x")
        (self.folder / "我自己留的.db.gz").write_bytes(b"x")
        newest = backup_db.make_backup(db.db_file(), self.folder, keep=3)
        self.assertEqual(
            sorted(path.name for path in self.folder.iterdir()),
            sorted(["stardew-20260104-041000.db.gz", "stardew-20260105-041000.db.gz", newest.name, "我自己留的.db.gz"]),
        )

    def test_half_filled_oss_settings_are_reported(self) -> None:
        blank = dict.fromkeys(backup_db._OSS_NAMES, "")
        with mock.patch.dict(os.environ, blank):
            self.assertFalse(backup_db.upload(self.folder))
        with mock.patch.dict(os.environ, {**blank, "BACKUP_OSS_BUCKET": "b", "BACKUP_OSS_KEY_SECRET": "very-secret"}):
            with self.assertRaises(backup_db.BackupError) as caught:
                backup_db.upload(self.folder)
        self.assertIn("BACKUP_OSS_ENDPOINT", str(caught.exception))
        self.assertNotIn("very-secret", str(caught.exception))

    def test_failed_upload_is_shown_to_the_admin(self) -> None:
        with (
            mock.patch.object(backup_db, "FOLDER", self.folder),
            mock.patch.object(backup_db, "upload", side_effect=backup_db.BackupError("没有传到 OSS（NoSuchBucket）")),
            mock.patch.object(backup_db, "load_dotenv"),
            mock.patch.object(sys, "argv", ["backup_db.py"]),
            mock.patch("sys.stderr"),
        ):
            self.assertEqual(backup_db.main(), 1)
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        state = main.backup_state()
        self.assertFalse(state["good"])
        self.assertIn("NoSuchBucket", state["text"])

    def test_admin_page_warns_when_backups_stop(self) -> None:
        self.assertIsNone(main.backup_state())
        with mock.patch.dict(os.environ, {"SITE_HTTPS": "1"}):
            self.assertIn("还没有备份", main.backup_state()["text"])
        path = db.db_file().with_name("backup_status.json")
        for hours, good in ((2, True), (40, False)):
            at = datetime.now(timezone.utc) - timedelta(hours=hours)
            path.write_text(json.dumps({"at": at.isoformat(), "ok": True, "message": "本机和 OSS 都有"}), "utf-8")
            self.assertEqual(main.backup_state()["good"], good)
        admin = self.client()
        self.register(admin, "站长")
        self.sql("UPDATE users SET role='admin' WHERE username='站长'")
        self.assertIn("超过一天半没有备份", admin.get("/admin").text)


class PublicPageTest(SiteCase):
    def test_privacy_page_says_where_questions_go(self) -> None:
        page = self.client()
        with mock.patch.dict(os.environ, {"CHAT_PROVIDER": "cloud", "CLOUD_MODEL": "", "SITE_CONTACT": "help@example.com"}):
            text = page.get("/privacy").text
        self.assertIn("会发给阿里云", text)
        self.assertIn("qwen3.8-flash", text)
        self.assertIn("help@example.com", text)
        with mock.patch.dict(os.environ, {"CHAT_PROVIDER": "ollama"}):
            self.assertNotIn("会发给阿里云", page.get("/privacy").text)

    def test_register_asks_for_consent_and_footer_shows_filing_number(self) -> None:
        with mock.patch.dict(os.environ, {"SITE_ICP": "京ICP备00000000号"}):
            text = self.client().get("/me").text
        self.assertRegex(text, r'name="agree"[^>]*required')
        self.assertIn('href="/privacy"', text)
        self.assertIn("京ICP备00000000号", text)

    def test_donate_link_shows_only_with_a_safe_address(self) -> None:
        for url, shown in (("", False), ("javascript:alert(1)", False), ("https://example.com/me", True)):
            with mock.patch.dict(os.environ, {"SITE_DONATE_URL": url}):
                text = self.client().get("/privacy").text
            self.assertEqual("为爱发电" in text, shown, url)
            self.assertEqual(f'href="{url}"' in text, shown, url)

    def test_api_docs_are_not_public(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client().get(path).status_code, 404)

    def test_cloud_status_does_not_look_for_ollama(self) -> None:
        with (
            mock.patch.dict(os.environ, {"CHAT_PROVIDER": "cloud"}),
            mock.patch.object(main, "ollama_model_names", side_effect=AssertionError),
            mock.patch.object(main.chat_model, "unavailable", return_value=""),
        ):
            self.assertTrue(self.client().get("/api/ask/status").json()["chat_ready"])


class ServerSettingsTest(unittest.TestCase):
    def test_https_cookie_and_no_local_model_packages(self) -> None:
        """像服务器那样启动：没装本地模型的包，登录 Cookie 只走 HTTPS。"""
        code = """
import sys
for name in ("chromadb", "langchain", "langchain_classic", "langchain_chroma", "langchain_ollama", "ollama"):
    sys.modules[name] = None
import pathlib
from app import db
db._DB_FILE = pathlib.Path(sys.argv[1]) / "t.db"
db.init_db()
from fastapi.testclient import TestClient
from app import main
from app.rag import sticks_to_source
with TestClient(main.app, base_url="https://testserver") as client:
    assert client.get("/").status_code == 200
    reply = client.post("/api/ask", json={"question": "防风草种子多少钱"})
    assert reply.status_code == 200, reply.text
    print(reply.headers["set-cookie"])
print(sticks_to_source("卖 20 金", "价格 20金", "多少钱"))
"""
        env = {
            **os.environ,
            "SESSION_SECRET": "test-only-secret-test-only-secret-1234",
            "SITE_HTTPS": "1",
            "CHAT_PROVIDER": "cloud",
            "CLOUD_API_KEY": "sk-test",
            "CLOUD_BASE_URL": "http://127.0.0.1:9/v1",
            "PYTHONIOENCODING": "utf-8",
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            done = subprocess.run(
                [sys.executable, "-W", "ignore", "-c", code, folder],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])
        self.assertIn("secure", done.stdout.lower())

    def test_server_files_use_linux_line_endings(self) -> None:
        names = ["deploy/setup.sh", "deploy/Caddyfile", "deploy/stardew-qa.service"]
        listed = subprocess.run(
            ["git", "check-attr", "eol", *names], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
        ).stdout
        self.assertEqual(len(re.findall(r"eol: lf", listed)), len(names), listed)


if __name__ == "__main__":
    unittest.main()
