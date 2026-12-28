from __future__ import annotations

import unittest

from app.db import init_db


class AskScopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_unrelated_code_request_is_refused_before_wiki_search(self) -> None:
        from app.ai import _off_topic_reply, answer_question

        question = "给我写一个贪吃蛇代码"
        self.assertIsNotNone(_off_topic_reply(question))
        result = answer_question(question)
        self.assertEqual(result.get("mode"), "off")
        self.assertNotIn("贪吃蛇代码示例", result.get("answer") or "")
        self.assertEqual(result.get("sources") or [], [])

    def test_followup_history_does_not_reuse_previous_wiki_notes(self) -> None:
        from app.wiki_query import notes_for_model

        packed = notes_for_model(
            "给我写一个贪吃蛇代码",
            history=[{"q": "防风草种子多少钱", "a": "杂货店 20"}],
        )
        self.assertIsNone(packed)

    def test_price_prompt_does_not_tell_model_to_sum_unless_asked(self) -> None:
        from app.ai import _CALC_SYSTEM

        self.assertNotIn("都由你根据资料完成", _CALC_SYSTEM)
        self.assertIn("没问", _CALC_SYSTEM)


if __name__ == "__main__":
    unittest.main()
