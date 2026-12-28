from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app import main, moderation
from tests.site_case import SiteCase

HIDDEN = "你这个智障"  # 审核级
BANNED = "傻逼"  # 拦截级


class ModerationTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin, self.a, self.b, self.c = (
            self.member(n, name) for n, name in enumerate(("站长", "小明", "小红", "小刚"), start=1)
        )
        self.sql("UPDATE users SET role='admin' WHERE id=1")

    def member(self, n: int, name: str):
        client = self.client(f"203.0.113.{n}")
        self.assertEqual(self.register(client, name).status_code, 303)
        return client

    def say(self, client, to: int, body: str = "你好"):
        return client.post(f"/chat/{to}", data={"body": body})

    def post(self, client, body: str = "正文", title: str = "标题") -> str:
        page = client.post("/forum/new", data={"title": title, "body": body})
        self.assertEqual(page.status_code, 303)
        return page.headers["location"]

    def report(self, client, kind: str, target: int, reason: str = "辱骂攻击"):
        return client.post("/report", data={"kind": kind, "id": target, "reason": reason, "note": "请看"})

    def bodies(self) -> list[str]:
        return [r["body"] for r in self.rows("SELECT body FROM messages ORDER BY id")]

    # ---- 私信 ----

    def test_stranger_gets_one_message_until_reply(self) -> None:
        self.assertEqual(self.say(self.a, 3, "第一条").status_code, 303)
        page = self.say(self.a, 3, "第二条写了很久")
        self.assertEqual(page.status_code, 403)
        self.assertIn("第二条写了很久", page.text)
        self.assertIn("对方回复之前", self.a.get("/chat/3").text)
        self.say(self.b, 2, "回你")
        self.assertEqual(self.say(self.a, 3, "第三条").status_code, 303)
        self.assertEqual(self.bodies(), ["第一条", "回你", "第三条"])

    def test_chat_page_can_tell_when_a_message_arrives(self) -> None:
        def latest(client) -> int:
            return client.get("/api/chat/latest").json()["latest"]

        self.assertEqual(self.client().get("/api/chat/latest").status_code, 401)
        self.assertEqual(latest(self.a), 0)
        self.say(self.b, 2, "在吗")
        self.assertEqual(latest(self.a), 1)
        self.assertIn('data-latest="1"', self.a.get("/chat").text)
        self.assertIn('data-latest="1"', self.a.get("/chat/3").text)
        # 别人之间的私信和我无关，编号不变，也就看不出他们在聊。
        self.say(self.c, 3, "你好")
        self.assertEqual(latest(self.a), 1)
        self.assertEqual(latest(self.b), 2)

    def test_parallel_first_messages_send_only_one(self) -> None:
        user = dict(self.rows("SELECT * FROM users WHERE id=2")[0])

        def one(n: int) -> bool:
            try:
                main.send_message(user, 3, f"第{n}条")
                return True
            except moderation.Refused:
                return False

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(one, range(8))), 1)
        self.assertEqual(len(self.bodies()), 1)

    def test_new_strangers_per_day_are_limited(self) -> None:
        for n in range(5, 16):
            self.sql("INSERT INTO users(id, username, password_hash, created_at) VALUES (?, ?, 'x', '')", n, f"路人{n}")
        codes = [self.say(self.a, n).status_code for n in range(5, 16)]
        self.assertEqual(codes, [303] * 10 + [429])

    def test_admin_can_message_without_waiting(self) -> None:
        self.assertEqual([self.say(self.admin, 2).status_code for _ in range(3)], [303] * 3)

    def test_block_stops_messages_shares_and_notices(self) -> None:
        self.say(self.a, 3)
        self.say(self.b, 2)
        url = self.post(self.b)
        self.a.post(f"{url}/comments", data={"body": "骚扰评论"})
        self.a.post(f"{url}/like", data={})
        self.assertIn("骚扰评论", self.b.get("/notices").text)
        self.assertEqual(self.b.post("/u/2/block", data={"on": 1}).headers["location"], "/u/0002")
        self.assertEqual(self.say(self.a, 3).status_code, 403)
        share = self.a.post(f"{url}/share", data={"to": 3}, headers={"X-Stay": "1"})
        self.assertEqual((share.status_code, share.json()["ok"]), (403, False))
        self.assertEqual(self.say(self.b, 2).status_code, 403)
        self.assertNotIn("骚扰评论", self.b.get("/notices").text)
        self.assertNotIn("赞了你", self.b.get("/likes").text)
        self.assertIn("小明", self.b.get("/me/settings").text)
        self.b.post("/u/2/block", data={"on": 0})
        self.assertEqual(self.say(self.a, 3).status_code, 303)

    def test_block_needs_login_and_stays_on_site(self) -> None:
        self.assertTrue(self.client().post("/u/2/block", data={"on": 1}).headers["location"].startswith("/me"))
        back = self.b.post("/u/2/block", data={"on": 1, "next": "//evil.com"}).headers["location"]
        self.assertEqual(back, "/u/0002")
        self.assertEqual(self.b.post("/u/3/block", data={"on": 1}).status_code, 404)

    # ---- 敏感词 ----

    def test_banned_words_are_refused_everywhere(self) -> None:
        url = self.post(self.a)
        self.assertEqual(self.a.post("/forum/new", data={"title": BANNED, "body": "x"}).status_code, 403)
        self.assertEqual(self.a.post(f"{url}/comments", data={"body": BANNED}).status_code, 403)
        self.assertEqual(self.say(self.a, 3, BANNED).status_code, 403)
        self.assertEqual(self.register(self.client("198.51.100.1"), BANNED).status_code, 400)
        renamed = self.a.post("/me/username", data={"username": "智障儿童"}).headers["location"]
        self.assertIn("error=", renamed)
        self.assertEqual((len(self.rows("SELECT 1 FROM posts")), self.rows("SELECT 1 FROM comments"), self.bodies()), (1, [], []))

    def test_pending_post_is_only_seen_by_author_and_admin(self) -> None:
        url = self.post(self.a, f"{HIDDEN} @0003", title="待审标题")
        for client in (self.b, self.client()):
            self.assertEqual(client.get(url).status_code, 404)
            for path in ("/forum", "/u/2"):
                self.assertNotIn("待审标题", client.get(path).text)
        self.assertNotIn("待审标题", self.b.get("/notices").text)
        for act in ("like", "save", "share", "comments"):
            data = {"to": 1, "body": "x"}
            self.assertEqual(self.b.post(f"{url}/{act}", data=data).status_code, 404, act)
        self.assertEqual(self.b.get("/report", params={"kind": "post", "id": 1}).status_code, 404)
        self.assertIn("审核", self.a.get(url).text)
        self.assertIn("待审标题", self.a.get("/me").text)
        self.assertIn("待审标题", self.admin.get("/admin/review").text)
        self.admin.post("/admin/pending/post/1", data={"act": "pass"})
        self.assertIn("待审标题", self.b.get("/forum").text)
        self.assertIn("待审标题", self.b.get("/notices").text)

    def test_pending_post_cannot_be_shared(self) -> None:
        self.say(self.a, 3)
        url = self.post(self.a, HIDDEN)
        self.assertEqual(self.a.post(f"{url}/share", data={"to": 3}).status_code, 403)

    def test_pending_comment_hidden_then_rejected(self) -> None:
        url = self.post(self.b)
        self.a.post(f"{url}/comments", data={"body": HIDDEN})
        self.assertNotIn(HIDDEN, self.b.get(url).text)
        self.assertNotIn(HIDDEN, self.b.get("/notices").text)
        self.assertIn("0 条回复", self.b.get("/forum").text)
        self.assertIn(HIDDEN, self.a.get(url).text)
        self.assertEqual(self.a.post(f"{url}/comments", data={"body": "接着说", "parent_id": 1}).status_code, 403)
        self.admin.post("/admin/pending/comment/1", data={"act": "reject"})
        self.assertEqual(self.rows("SELECT 1 FROM comments"), [])
        again = self.admin.post("/admin/pending/comment/1", data={"act": "pass"}).headers["location"]
        self.assertIn("error=", again)

    def test_word_rules(self) -> None:
        for text in (BANNED, "傻\u200b逼", "ＮＭＳＬ", "你个cnm！"):
            self.assertEqual(moderation.screen(text)[0], "拦截", text)
        for text in ("傻 逼", "傻*逼", "SB", HIDDEN):
            self.assertEqual(moderation.screen(text)[0], "审核", text)
        for text in ("usb 接口", "都是妈妈逼我的。", "姑妈的菜谱", "赌场在哪里", "怎么杀史莱姆"):
            self.assertEqual(moderation.screen(text)[0], "", text)

    def test_word_file_reloads_and_accepts_old_notepad_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "words.txt"
            with mock.patch.object(moderation, "WORDS_FILE", path), mock.patch.object(moderation, "_words_stamp", None):
                path.write_text("[拦截]\n甲乙", encoding="utf-8")
                self.assertEqual(moderation.screen("甲乙")[0], "拦截")
                path.write_text("[审核]\n甲乙丙", encoding="gb18030")
                self.assertEqual((moderation.screen("甲乙")[0], moderation.screen("甲乙丙")[0]), ("", "审核"))
        moderation._words_stamp = None

    # ---- 禁言 ----

    def test_muted_user_can_read_but_not_speak(self) -> None:
        self.say(self.b, 2)
        url = self.post(self.b)
        self.admin.post("/admin/users/2/mute", data={"days": "7"})
        tries = (
            self.a.post("/forum/new", data={"title": "t", "body": "b"}),
            self.a.post(f"{url}/comments", data={"body": "b"}),
            self.say(self.a, 3),
            self.a.post(f"{url}/share", data={"to": 3}),
        )
        self.assertEqual([page.status_code for page in tries], [403] * 4)
        for path in ("/me", url, "/chat/3", "/forum/new"):
            page = self.a.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn("你被禁言到", page.text, path)
        self.assertIn("禁言中", self.admin.get("/admin").text)
        self.admin.post("/admin/users/2/mute", data={"days": "0"})
        self.assertEqual(self.say(self.a, 3).status_code, 303)

    def test_mute_expires_and_forever_does_not(self) -> None:
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
        self.sql("UPDATE users SET muted_until=? WHERE id=2", past)
        self.post(self.a)
        self.admin.post("/admin/users/2/mute", data={"days": "forever"})
        self.assertIn("永久禁言", self.a.get("/me").text)
        self.assertIn("error=", self.admin.post("/admin/users/1/mute", data={"days": "1"}).headers["location"])

    # ---- 举报 ----

    def test_admin_sees_only_the_reported_message(self) -> None:
        self.say(self.a, 3, "没被举报的悄悄话")
        self.say(self.b, 2, "我的回复")
        self.say(self.a, 3, "难听的话")
        self.assertEqual(self.report(self.b, "message", 3).status_code, 200)
        page = self.admin.get("/admin/review").text
        self.assertIn("难听的话", page)
        self.assertNotIn("没被举报的悄悄话", page)
        self.assertNotIn("我的回复", page)

    def test_only_the_receiver_can_report_a_message(self) -> None:
        self.say(self.a, 3, "悄悄话")
        for client in (self.a, self.c, self.admin):
            self.assertEqual(self.report(client, "message", 1).status_code, 404)
            self.assertNotIn("悄悄话", client.get("/report", params={"kind": "message", "id": 1}).text)
        self.assertEqual(self.rows("SELECT 1 FROM reports"), [])

    def test_report_survives_deletion_and_can_be_punished(self) -> None:
        url = self.post(self.a, "骂人的正文")
        self.report(self.b, "post", 1)
        self.report(self.b, "post", 1)
        self.report(self.c, "post", 1, "骚扰")
        self.assertEqual(len(self.rows("SELECT 1 FROM reports")), 2)
        self.assertIn("审核和举报（1）", self.admin.get("/me").text)
        self.a.post(f"{url}/delete")
        page = self.admin.get("/admin/review").text
        self.assertIn("骂人的正文", page)
        self.assertIn("2 人举报", page)
        self.admin.post("/admin/reports/post/1", data={"act": "punish", "mute": "1"})
        self.assertEqual({r["result"] for r in self.rows("SELECT result FROM reports")}, {"禁言1 天"})
        self.assertEqual(self.say(self.a, 3).status_code, 403)

    def test_handle_report_by_removing_or_ignoring(self) -> None:
        url = self.post(self.a)
        self.a.post(f"{url}/comments", data={"body": "坏评论"})
        self.a.post(f"{url}/comments", data={"body": "好评论"})
        self.report(self.b, "comment", 1)
        self.report(self.b, "comment", 2)
        nothing = self.admin.post("/admin/reports/comment/1", data={"act": "punish"}).headers["location"]
        self.assertIn("error=", nothing)
        self.admin.post("/admin/reports/comment/1", data={"act": "punish", "remove": "1"})
        self.admin.post("/admin/reports/comment/2", data={"act": "ignore"})
        self.assertEqual([r["body"] for r in self.rows("SELECT body FROM comments")], ["好评论"])
        self.assertIn("没有待处理的举报", self.admin.get("/admin/review").text)

    def told(self, client) -> str:
        return client.get("/notices").text

    def test_people_are_told_the_result(self) -> None:
        self.post(self.a, HIDDEN, "待审标题")
        self.admin.post("/admin/pending/post/1", data={"act": "reject", "reason": "辱骂攻击"})
        page = self.told(self.a)
        self.assertIn("你的帖子没有通过审核，已经删除。原因：辱骂攻击。", page)
        self.assertIn("待审标题", page)

        self.post(self.a, "正文", "被举报的帖子")
        self.report(self.b, "post", 2, "骚扰")
        self.admin.post("/admin/reports/post/2", data={"act": "punish", "remove": "1", "mute": "7"})
        page = self.told(self.a)
        self.assertIn("删除内容，禁言7 天。原因：骚扰。", page)
        self.assertNotIn("小红", page)
        self.assertIn("你举报的帖子已经处理，谢谢。", self.told(self.b))
        self.assertNotIn("禁言", self.told(self.b))
        self.assertNotIn("管理员", self.told(self.c))

        bad = self.admin.post("/admin/pending/post/1", data={"act": "reject", "reason": "乱写"}).headers["location"]
        self.assertIn("error=", bad)

    def test_report_notices_do_not_leak_messages_or_reporters(self) -> None:
        self.say(self.a, 3, "很难听的私信")
        self.report(self.b, "message", 1)
        self.admin.post("/admin/reports/message/1", data={"act": "ignore"})
        page = self.told(self.b)
        self.assertIn("你举报的私信管理员看过了，没有发现违规。", page)
        self.assertNotIn("很难听", page)
        self.assertNotIn("管理员", self.told(self.a))

    def test_direct_mute_and_delete_are_told_and_counted_as_unread(self) -> None:
        url = self.post(self.a, "正文", "要删的帖子")
        self.told(self.a)
        self.sql("UPDATE notice_reads SET read_at='2020-01-01T00:00:00+00:00'")
        self.admin.post(f"{url}/delete")
        self.admin.post("/admin/users/2/mute", data={"days": "forever"})
        conn = main.connect()
        self.assertTrue(main.notices_unread(conn, 2))
        conn.close()
        page = self.told(self.a)
        self.assertIn("管理员删除了你的帖子。", page)
        self.assertIn("管理员对你永久禁言", page)
        own = self.post(self.b)
        self.b.post(f"{own}/delete")
        self.assertNotIn("管理员", self.told(self.b))

    def test_feedback_page(self) -> None:
        for question, helpful in (("南瓜几天成熟", False), ("草莓多少钱", True)):
            data = {"question": question, "answer": "<b>回答</b>", "mode": "cloud", "helpful": helpful}
            self.a.post("/api/ask/feedback", json=data)
        page = self.admin.get("/admin/feedback").text
        self.assertIn("南瓜几天成熟", page)
        self.assertNotIn("草莓多少钱", page)
        self.assertNotIn("<b>回答</b>", page)
        self.assertIn("草莓多少钱", self.admin.get("/admin/feedback?show=all").text)
        self.assertEqual(self.a.get("/admin/feedback").status_code, 303)

    def test_review_tools_are_admin_only(self) -> None:
        self.post(self.a, HIDDEN)
        for client in (self.b, self.client()):
            self.assertEqual(client.get("/admin/review").status_code, 303)
            for path, data in (
                ("/admin/pending/post/1", {"act": "pass"}),
                ("/admin/reports/post/1", {"act": "ignore"}),
                ("/admin/users/2/mute", {"days": "1"}),
            ):
                self.assertEqual(client.post(path, data=data).status_code, 303)
        self.assertEqual(self.rows("SELECT pending FROM posts")[0]["pending"], 1)
        self.assertEqual(self.rows("SELECT muted_until FROM users WHERE id=2")[0]["muted_until"], "")


if __name__ == "__main__":
    unittest.main()
