from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

os.environ.setdefault("SESSION_SECRET", "test-only-secret-test-only-secret-1234")

from fastapi.testclient import TestClient

from app import db, limits, main

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "pass-word-1"
RECOVERY = "口令-足够-长的"


class PublicSafetyTest(unittest.TestCase):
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
        data = {"username": name, "password": PASSWORD, "recovery": RECOVERY, **extra}
        return client.post("/me/register", data=data)

    def login(self, client: TestClient, name: str, password: str = PASSWORD, next: str = "/"):
        return client.post("/me/login", data={"username": name, "password": password, "next": next})

    def rows(self, sql: str, *args) -> list:
        conn = db.connect()
        found = conn.execute(sql, args).fetchall()
        conn.close()
        return found

    # ---- 管理员和密钥 ----

    def test_second_user_named_sheldon_is_not_admin(self) -> None:
        self.register(self.client("203.0.113.1"), "第一个")
        self.register(self.client("203.0.113.2"), "Sheldon")
        db.init_db()
        row = self.rows("SELECT id, role FROM users WHERE username='Sheldon'")[0]
        self.assertEqual((row["id"], row["role"]), (2, "user"))

    def test_existing_admin_keeps_role_after_restart(self) -> None:
        self.register(self.client(), "站长")
        conn = db.connect()
        conn.execute("UPDATE users SET role='admin' WHERE username='站长'")
        conn.commit()
        conn.close()
        db.init_db()
        self.assertEqual(self.rows("SELECT role FROM users")[0]["role"], "admin")

    def test_site_refuses_to_start_without_a_real_secret(self) -> None:
        code = "from app.auth import session_secret; session_secret()"
        for value in ("", "stardew-qa-local-secret"):
            done = subprocess.run(
                [sys.executable, "-c", code],
                cwd=ROOT,
                env={**os.environ, "SESSION_SECRET": value, "PYTHONIOENCODING": "utf-8"},
                capture_output=True,
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("SESSION_SECRET", done.stderr.decode("utf-8"))

    # ---- 跳转和冒名 ----

    def test_login_never_redirects_off_site(self) -> None:
        self.register(self.client(), "小明同学")
        for url in ("https://evil.com", "//evil.com", "/\\evil.com", "/\t/evil.com", "javascript:alert(1)"):
            page = self.login(self.client(), "小明同学", next=url)
            self.assertEqual((page.status_code, page.headers["location"]), (303, "/me"), url)
        self.assertEqual(self.login(self.client(), "小明同学", next="/forum?a=1").headers["location"], "/forum?a=1")
        self.assertNotIn("evil.com", self.client().get("/me", params={"next": "//evil.com"}).text.split("</form>")[-2])

    def test_comment_name_is_always_the_account_name(self) -> None:
        client = self.client()
        self.register(client, "小红同学")
        post = client.post("/forum/new", data={"title": "标题", "body": "正文"}).headers["location"]
        client.post(f"{post}/comments", data={"body": "你好", "nickname": "站长"})
        self.assertEqual([r["nickname"] for r in self.rows("SELECT nickname FROM comments")], ["小红同学"])

    def test_confusing_usernames_are_refused(self) -> None:
        for index, name in enumerate(("站\u200b长", "站\u3164长", "@0001", "0001")):
            page = self.register(self.client(f"198.51.100.{index}"), name)
            self.assertEqual(page.status_code, 400, repr(name))
        self.assertEqual(self.rows("SELECT id FROM users"), [])

    def test_login_with_handle(self) -> None:
        self.register(self.client(), "小明同学")
        self.assertEqual(self.login(self.client(), "@0001").status_code, 303)

    # ---- 频率限制 ----

    def test_mass_registration_from_one_network_stops(self) -> None:
        codes = [self.register(self.client(), f"小号{n}").status_code for n in range(8)]
        self.assertEqual(codes, [303] * 5 + [429] * 3)
        self.assertEqual(self.register(self.client("203.0.113.9"), "别的网络").status_code, 303)

    def test_wrong_passwords_lock_only_that_network(self) -> None:
        self.register(self.client(), "小明同学")
        bad = [self.login(self.client("198.51.100.7"), "小明同学", "wrong").status_code for _ in range(9)]
        self.assertEqual(bad, [400] * 8 + [429])
        self.assertEqual(self.login(self.client("198.51.100.7"), "小明同学").status_code, 429)
        self.assertEqual(self.login(self.client(), "小明同学").status_code, 303)

    def test_successful_login_clears_failures(self) -> None:
        self.register(self.client(), "小明同学")
        for _ in range(2):
            for _ in range(6):
                self.login(self.client(), "小明同学", "wrong")
            self.assertEqual(self.login(self.client(), "小明同学").status_code, 303)

    def test_recovery_guessing_locks_even_across_networks(self) -> None:
        self.register(self.client(), "小明同学")

        def forgot(ip: str, code: str) -> int:
            data = {"username": "小明同学", "recovery": code, "new_password": "changed-123"}
            return self.client(ip).post("/me/forgot", data=data).status_code

        self.assertEqual([forgot(f"198.51.100.{n}", f"猜{n}") for n in range(6)], [400] * 5 + [429])
        self.assertEqual(forgot("198.51.100.99", RECOVERY), 429)
        self.assertEqual(self.login(self.client(), "小明同学").status_code, 303)

    def test_posts_and_messages_are_limited(self) -> None:
        client = self.client()
        self.register(client, "小明同学")
        self.register(self.client("203.0.113.2"), "小红同学")
        posts = [client.post("/forum/new", data={"title": "刷", "body": "屏"}).status_code for _ in range(6)]
        self.assertEqual(posts, [303] * 5 + [429])
        chats = [client.post("/chat/2", data={"body": "在吗"}).status_code for _ in range(21)]
        self.assertEqual(chats, [303] * 20 + [429])
        self.assertEqual(len(self.rows("SELECT id FROM messages")), 20)

    def test_ask_is_limited_for_guests_and_whole_site(self) -> None:
        reply = {"answer": "好", "sources": [], "mode": "off"}
        with mock.patch.object(main, "answer_question", return_value=reply) as asked:
            ask = lambda ip: self.client(ip).post("/api/ask", json={"question": "南瓜是哪个季节的"})
            self.assertEqual([ask("203.0.113.1").status_code for _ in range(6)], [200] * 5 + [429])
            stream = self.client().post("/api/ask/stream", json={"question": "南瓜是哪个季节的"})
            self.assertEqual(stream.status_code, 429)
            self.assertIn("提问太频繁", stream.json()["detail"])
            with mock.patch.dict(os.environ, {"ASK_DAILY_LIMIT": "6"}):
                self.assertEqual([ask(f"198.51.100.{n}").status_code for n in range(2)], [200, 429])
            self.assertEqual(asked.call_count, 6)

    def test_parallel_requests_cannot_slip_through(self) -> None:
        def one(_n: int) -> bool:
            try:
                limits.hit("post", 1, "")
                return True
            except limits.RateLimited:
                return False

        with ThreadPoolExecutor(12) as pool:
            self.assertEqual(sum(pool.map(one, range(40))), 5)

    def test_limit_expires_and_ip_is_not_stored(self) -> None:
        self.register(self.client("203.0.113.77"), "小明同学")
        self.assertFalse([r for r in self.rows("SELECT who FROM rate_hits") if "203.0.113" in r["who"]])
        for _ in range(5):
            limits.hit("post", 1, "")
        later = limits.time.time() + 11 * limits.MINUTE
        with mock.patch.object(limits.time, "time", return_value=later):
            limits.hit("post", 1, "")

    # ---- 安全口令 ----

    def test_recovery_code_rules(self) -> None:
        for index, code in enumerate(("1234567", "aaaaaaaa", PASSWORD)):
            page = self.register(self.client(f"198.51.100.{index}"), "小明同学", recovery=code)
            self.assertEqual(page.status_code, 400, code)

    def test_old_accounts_are_reminded_until_they_change_it(self) -> None:
        client = self.client()
        self.register(client, "小明同学")
        self.assertNotIn("安全口令可能太短", client.get("/me").text)
        conn = db.connect()
        conn.execute("UPDATE users SET recovery_ok=0")
        conn.commit()
        conn.close()
        self.assertIn("安全口令可能太短", client.get("/me").text)
        client.post("/me/recovery", data={"recovery": "新的-更长-口令"})
        self.assertNotIn("安全口令可能太短", client.get("/me").text)


if __name__ == "__main__":
    unittest.main()
