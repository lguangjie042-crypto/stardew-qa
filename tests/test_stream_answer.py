from __future__ import annotations

import unittest
from unittest import mock

from app import ai


def _events(ok: bool, text: str) -> list[dict]:
    holder = {"ok": ok, "text": text}
    packed = {"notes": "要点", "sources": [{"title": "农作物"}]}
    with (
        mock.patch.object(ai, "_ollama_chat_ready", return_value=True),
        mock.patch.object(ai, "_retrieve", return_value=packed),
        mock.patch.object(ai, "_model_answer_stream", return_value=(holder, iter([text]))),
    ):
        return list(ai.stream_answer("有多少种农作物"))


class StreamAnswerTest(unittest.TestCase):
    def test_rejected_answer_is_replaced(self) -> None:
        events = _events(False, "有19种农作物。")
        replaced = [event for event in events if event["kind"] == "replace"]
        self.assertEqual(len(replaced), 1)
        self.assertIn("没有根据 Wiki 资料算出结果", replaced[0]["text"])
        self.assertEqual(events[-1]["kind"], "done")

    def test_accepted_answer_is_kept(self) -> None:
        events = _events(True, "南瓜是秋季的。")
        self.assertNotIn("replace", [event["kind"] for event in events])


if __name__ == "__main__":
    unittest.main()
