from __future__ import annotations

import unittest
from unittest import mock

from app.db import init_db


class ModelCalcRetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_addition_notes_keep_spring_and_autumn_seed_prices_apart(self) -> None:
        from app.wiki_query import notes_for_model

        packed = notes_for_model("春天最贵的种子单价加上秋天最贵种子单价是多少")
        self.assertIsNotNone(packed)
        notes = packed.get("notes") or ""
        self.assertIn("春季", notes)
        self.assertIn("秋季", notes)
        self.assertIn("仙人掌种子", notes)
        self.assertIn("蔓越莓种子", notes)
        self.assertIn("150", notes)
        self.assertIn("240", notes)
        self.assertNotIn("按 Wiki 里", notes)
        self.assertNotIn("最贵的是", notes)
        self.assertNotIn("你问的是", notes)

    def test_gift_notes_include_abigail_gift_lists(self) -> None:
        from app.wiki_query import notes_for_model

        packed = notes_for_model("阿比盖尔喜欢什么礼物")
        self.assertIsNotNone(packed)
        notes = packed.get("notes") or ""
        self.assertIn("阿比盖尔", notes)
        self.assertNotIn("紫水晶", notes)  # 最爱的礼物，问「喜欢」时不给
        self.assertIn("石英", notes)
        self.assertNotIn("你问的是", notes)
        titles = {item.get("title") for item in packed.get("sources") or []}
        self.assertIn("阿比盖尔", titles)

    def test_ask_pipeline_does_not_return_prepared_compare_sentence(self) -> None:
        from app import ai

        said = "春季最贵的是仙人掌种子，150金；秋季最贵的是蔓越莓种子，240金。一共 390 金。"
        # 换成假的模型：不花钱，也不用开本机 Ollama。这里要确认的是，计算题交给了模型。
        with (
            mock.patch.object(ai.chat_model, "stream", return_value=iter([said])) as asked,
            mock.patch.object(ai.chat_model, "unavailable", return_value=""),
            mock.patch.object(ai, "answer_cache", mock.Mock(find=lambda *_: "")),
        ):
            result = ai.answer_question("春天最贵的种子单价加上秋天最贵种子单价是多少")
        asked.assert_called_once()
        self.assertEqual(result["answer"], said)
        self.assertNotEqual(result["mode"], "wiki")


if __name__ == "__main__":
    unittest.main()
