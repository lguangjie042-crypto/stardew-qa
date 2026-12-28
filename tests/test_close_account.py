from __future__ import annotations

import unittest

from app import auth, main
from tests.site_case import PASSWORD, SiteCase

NAME = "爱种瓜的小麦"


class CloseAccountTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin, self.me, self.friend = (
            self.client(f"203.0.113.{n}") for n in range(1, 4)
        )
        for client, name in ((self.admin, "站长"), (self.me, NAME), (self.friend, "朋友")):
            self.assertEqual(self.register(client, name).status_code, 303)
        self.sql("UPDATE users SET role='admin' WHERE id=1")

    def close(self, password: str = PASSWORD, client=None):
        return (client or self.me).post("/me/close", data={"password": password})

    def fill(self) -> None:
        """这个账号在每一处都留下点东西。"""
        self.me.post("/forum/new", data={"title": "我的瓜田", "body": "瓜田正文"})
        self.friend.post("/forum/new", data={"title": "朋友的帖子", "body": "正文"})
        self.me.post("/forum/2/comments", data={"body": "我的评论"})
        self.friend.post("/forum/2/comments", data={"body": "朋友回复你", "parent_id": "1"})
        # 旧数据：名字写在评论正文开头，或者用的是更早的名字。
        self.sql(
            "INSERT INTO comments(post_id, user_id, nickname, body, created_at) VALUES (2, 3, '朋友', ?, '2026-01-01')",
            f"回复 @{NAME}：好的",
        )
        self.sql(
            "INSERT INTO comments(post_id, user_id, nickname, body, created_at) VALUES (2, 2, ?, '旧评论', '2026-01-01')",
            f"{NAME}旧名",
        )
        self.me.post("/chat/3", data={"body": "我发的私信"})
        self.friend.post("/chat/2", data={"body": "朋友回的私信"})
        self.sql("UPDATE users SET email='me@example.com', avatar='cow' WHERE id=2")
        for table in ("post_likes", "post_saves"):
            self.sql(f"INSERT INTO {table}(user_id, post_id, created_at) VALUES (2, 2, '')")
        self.sql("INSERT INTO blocks(user_id, blocked_id, created_at) VALUES (2, 1, ''), (3, 2, '')")
        self.sql("INSERT INTO admin_notices(user_id, line, created_at) VALUES (2, '提醒', '')")
        self.me.get("/notices")
        self.me.get("/likes")

    def test_personal_data_is_removed_and_content_stays(self) -> None:
        self.fill()
        gone = self.close()
        self.assertEqual(gone.status_code, 303)
        self.assertIn("账号已注销", self.me.get(gone.headers["location"]).text)

        user = dict(self.rows("SELECT * FROM users WHERE id=2")[0])
        self.assertEqual(user["username"], "已注销用户0002")
        self.assertEqual((user["email"], user["recovery_hash"], user["password_hash"]), (None, None, ""))
        self.assertEqual(user["avatar"], "farmer")
        for table in ("post_likes", "post_saves", "blocks", "notice_reads", "like_reads", "admin_notices"):
            self.assertEqual(self.rows(f"SELECT * FROM {table} WHERE user_id=2"), [], table)
        self.assertEqual(len(self.rows("SELECT * FROM blocks WHERE user_id=3 AND blocked_id=2")), 1)

        self.assertEqual([r["body"] for r in self.rows("SELECT body FROM posts")], ["瓜田正文", "正文"])
        self.assertEqual([r["body"] for r in self.rows("SELECT body FROM messages")], ["我发的私信", "朋友回的私信"])
        self.assertEqual(len(self.rows("SELECT * FROM comments")), 4)
        # 整个数据库里都找不到原来的名字和邮箱。
        for table in [r["name"] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")]:
            for row in self.rows(f"SELECT * FROM {table}"):
                self.assertNotIn(NAME, str(tuple(row)), table)
                self.assertNotIn("me@example.com", str(tuple(row)), table)
        for path in ("/forum", "/forum/1", "/forum/2", "/forum/2?thread=1", "/u/0002", "/chat", "/chat/2"):
            page = self.friend.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertNotIn(NAME, page.text, path)
        self.assertIn("回复 @已注销用户0002：好的", [r["body"] for r in self.rows("SELECT body FROM comments")])

    def test_nobody_can_sign_in_or_write_to_a_closed_account(self) -> None:
        self.fill()
        other = self.client("203.0.113.9")
        self.login(other, NAME)
        self.assertEqual(other.get("/me/settings").status_code, 200)
        self.close()
        self.assertEqual(self.me.get("/me/settings").status_code, 303)
        self.assertEqual(other.get("/me/settings").status_code, 303)  # 另一台设备也退出了
        for name in (NAME, "已注销用户0002", "@0002"):
            for password in (PASSWORD, ""):
                self.assertNotEqual(self.login(self.client("198.51.100.7"), name, password or " ").status_code, 303)
        self.assertTrue(auth.reset_password("已注销用户0002", "", "new-password"))

        self.sql("DELETE FROM blocks")
        for client in (self.friend, self.admin):
            self.assertIn("对方已注销账号", client.get("/chat/2").text)
            self.assertEqual(client.post("/chat/2", data={"body": "在吗"}).status_code, 403)
        self.assertEqual(len(self.rows("SELECT * FROM messages")), 2)
        conn = main.connect()
        self.assertNotIn(2, [row["id"] for row in main.chat_peers(conn, 3)])  # 分享帖子时也不再列出
        conn.close()

    def test_wrong_password_and_admin_are_refused(self) -> None:
        self.assertIn("error=", self.close("wrong").headers["location"])
        self.assertIn("error=", self.close(client=self.admin).headers["location"])
        self.assertEqual(self.close(client=self.client()).headers["location"][:4], "/me?")
        self.assertEqual({r["username"] for r in self.rows("SELECT username FROM users")}, {"站长", NAME, "朋友"})
        self.assertIn("我要注销", self.me.get("/me/settings").text)
        self.assertNotIn("我要注销", self.admin.get("/me/settings").text)

    def test_admin_cannot_bring_it_back(self) -> None:
        self.close()
        self.assertIn("已注销", self.admin.get("/admin").text)
        for path, data in (("/admin/users/2", {"disabled": "0"}), ("/admin/users/2/mute", {"days": "1"})):
            self.assertIn("error=", self.admin.post(path, data=data).headers["location"], path)
        self.assertEqual(self.rows("SELECT disabled FROM users WHERE id=2")[0]["disabled"], 1)

    def test_content_can_still_be_reported(self) -> None:
        self.fill()
        self.close()
        self.friend.post("/report", data={"kind": "post", "id": 1, "reason": "其他", "note": ""})
        self.admin.post("/admin/reports/post/1", data={"act": "punish", "remove": "1"})
        self.assertEqual([r["title"] for r in self.rows("SELECT title FROM posts")], ["朋友的帖子"])
        self.assertEqual(self.rows("SELECT * FROM admin_notices WHERE user_id=2"), [])

    def test_name_is_reserved_but_the_old_name_is_free(self) -> None:
        self.close()
        self.assertEqual(self.register(self.client("198.51.100.1"), "已注销用户0009").status_code, 400)
        self.assertEqual(self.register(self.client("198.51.100.2"), NAME).status_code, 303)


if __name__ == "__main__":
    unittest.main()
