from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from app import ai, answer_cache, chat_model, limits
from app.db import init_db
from tests.site_case import SiteCase

NOTES = {"notes": "【南瓜】\n成熟需：13天\n季节：秋季", "sources": [], "answer": ""}


class DirectAnswerTest(unittest.TestCase):
    """答案现成的题不调用 AI。"""

    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def ask(self, question: str) -> str:
        with mock.patch.object(chat_model, "stream", side_effect=AssertionError("不该调用 AI")):
            reply = ai.answer_question(question)
        self.assertEqual(reply["mode"], "wiki", question)
        self.assertTrue(reply["sources"], question)
        return reply["answer"]

    def test_answers_without_ai(self) -> None:
        for question, facts in (
            ("有多少种水果？", ("一共有 27 种水果", "草莓", "杨桃")),
            ("有多少种鱼", ("一共有 71 种鱼",)),
            ("春季有哪些节日", ("春季一共有 3 个节日", "花舞节")),
            ("有多少种村民", ("34 位", "12 位")),
            ("防风草种子多少钱", ("杂货店 20金", "Joja超市 25金")),
            ("鸡舍要多少钱", ("4,000金", "木材（300）", "石头（100）")),
            ("畜棚升级需要什么", ("12,000金", "木材（450）", "25,000金")),
            ("传说之鱼卖多少钱", ("普通 5000金",)),
            ("克林特几点开门", ("9:00至16:00", "社区中心重建后的每个星期五")),
            ("玛妮的牧场几点开门", ("下午4:00", "周一和周二")),
            ("阿比盖尔喜欢什么礼物", ("石英", "骨笛", "除了蔬菜")),
            ("塞巴斯蒂安最爱什么礼物", ("泪晶", "青蛙蛋")),
        ):
            with self.subTest(question):
                answer = self.ask(question)
                for fact in facts:
                    self.assertIn(fact, answer)
        self.assertNotIn("蔬菜、", self.ask("阿比盖尔喜欢什么礼物"))

    def test_questions_with_more_conditions_still_need_ai(self) -> None:
        for question in (
            "买5个防风草种子要多少钱",
            "草莓和蓝莓哪个更贵",
            "有多少种鱼能在雨天钓到",
            "阿比盖尔喜欢哪些水果",
            "下水道怎么开门",
            "铱星草莓卖多少",
            "冬天能种什么作物",
            "温室多少钱",
        ):
            with self.subTest(question):
                self.assertEqual((ai._retrieve(question) or {"answer": ""})["answer"], "")


class AiUseTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.answers: list = []
        self.calls = 0

        def stream(_system, _user):
            self.calls += 1
            answer = self.answers.pop(0) if self.answers else "13天成熟。"
            if isinstance(answer, Exception):
                raise answer
            yield answer

        for patch in (
            mock.patch.object(ai, "_retrieve", side_effect=lambda *_: dict(NOTES)),
            mock.patch.object(chat_model, "stream", side_effect=stream),
            mock.patch.object(chat_model, "unavailable", return_value=""),
            mock.patch.object(chat_model, "provider", return_value="cloud"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, question: str, client=None) -> dict:
        return (client or self.client()).post("/api/ask", json={"question": question}).json()

    def test_same_question_is_answered_from_cache(self) -> None:
        first = self.ask("南瓜几天成熟")
        self.assertEqual(self.ask("南瓜几天成熟？", self.client("198.51.100.1")), first)
        self.assertEqual(self.calls, 1)
        self.assertNotIn("南瓜", json.dumps([tuple(row) for row in self.rows("SELECT key, question FROM ask_cache")]))

    def test_new_wiki_text_or_a_bad_mark_asks_again(self) -> None:
        self.ask("南瓜几天成熟")
        with mock.patch.dict(NOTES, {"notes": NOTES["notes"] + "\n售价：320"}):
            self.ask("南瓜几天成熟")
        self.assertEqual(self.calls, 2)
        self.client().post(
            "/api/ask/feedback",
            json={"question": "南瓜几天成熟", "answer": "13天成熟。", "mode": "cloud", "helpful": False},
        )
        self.ask("南瓜几天成熟")
        self.assertEqual(self.calls, 3)

    def test_each_person_has_a_daily_number_of_ai_answers(self) -> None:
        replies = [self.ask(f"南瓜几天成熟{n}") for n in "甲乙丙丁"]
        self.assertEqual([reply["mode"] for reply in replies], ["cloud"] * 3 + ["off"])
        self.assertIn("每人每天 3 次", replies[-1]["answer"])
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.ask("南瓜几天成熟甲")["mode"], "cloud")  # 答过的不算次数
        self.assertEqual(self.ask("南瓜几天成熟丁", self.client("198.51.100.1"))["mode"], "cloud")

        stream = self.client("198.51.100.1").post("/api/ask/stream", json={"question": "南瓜几天成熟甲"})
        self.assertIn("13天成熟", stream.text)

    def test_failed_answers_are_not_counted(self) -> None:
        self.answers = [chat_model.ChatError(), "要 99 天。", "要 98 天。"]
        self.assertEqual([self.ask("南瓜几天成熟")["mode"] for _ in range(2)], ["off", "off"])
        used = {row["scope"]: row["n"] for row in self.rows("SELECT scope, COUNT(*) AS n FROM rate_hits GROUP BY scope")}
        self.assertNotIn("ai_guest", used)
        self.assertEqual(used["ask_total"], 1)  # 第二次花了钱，全站的次数照算
        self.assertEqual(self.rows("SELECT * FROM ask_cache"), [])

    def test_whole_site_and_shared_network_have_limits(self) -> None:
        with mock.patch.dict(os.environ, {"ASK_DAILY_LIMIT": "2"}):
            modes = [self.ask(f"南瓜几天成熟{n}", self.client(f"198.51.100.{n}"))["mode"] for n in range(3)]
        self.assertEqual(modes, ["cloud", "cloud", "off"])
        with mock.patch.dict(os.environ, {"ASK_AI_PER_PERSON": "1"}):
            request = mock.Mock(client=mock.Mock(host="203.0.113.9"))
            for number in range(10):
                limits.spend_ai(request, {"id": number, "role": "user"})
            with self.assertRaises(limits.RateLimited):
                limits.spend_ai(request, {"id": 99, "role": "user"})

    def test_admin_is_only_held_by_the_site_limit(self) -> None:
        request = mock.Mock(client=mock.Mock(host="203.0.113.9"))
        for _ in range(5):
            limits.spend_ai(request, {"id": 1, "role": "admin"})
        with mock.patch.dict(os.environ, {"ASK_DAILY_LIMIT": "5"}), self.assertRaises(limits.RateLimited):
            limits.spend_ai(request, {"id": 1, "role": "admin"})

    def test_old_answers_expire(self) -> None:
        answer_cache.save("南瓜几天成熟", "要点", "提示", "13天")
        self.assertEqual(answer_cache.find("南瓜几天成熟", "要点", "提示"), "13天")
        self.sql("UPDATE ask_cache SET at = at - ?", 91 * 86400)
        self.assertEqual(answer_cache.find("南瓜几天成熟", "要点", "提示"), "")


if __name__ == "__main__":
    unittest.main()
