from __future__ import annotations

import unittest
from unittest import mock

from app import ai


def _events(ok: bool, text: str) -> list[dict]:
    result = {"ok": ok, "text": text, "error": ""}
    packed = {"notes": "要点", "sources": [{"title": "农作物"}]}
    with (
        mock.patch.object(ai.chat_model, "unavailable", return_value=""),
        mock.patch.object(ai, "_retrieve", return_value=packed),
        mock.patch.object(ai, "_model_answer_stream", return_value=(result, iter([text]))),
    ):
        return list(ai.stream_answer("有多少种农作物"))


class StreamAnswerTest(unittest.TestCase):
    def setUp(self) -> None:
        patch = mock.patch.object(ai, "answer_cache", mock.Mock(find=lambda *_: ""))  # 不读写真的数据库
        patch.start()
        self.addCleanup(patch.stop)

    def test_rejected_answer_is_replaced(self) -> None:
        events = _events(False, "有19种农作物。")
        replaced = [event for event in events if event["kind"] == "replace"]
        self.assertEqual(len(replaced), 1)
        self.assertIn("没有根据 Wiki 资料算出结果", replaced[0]["text"])
        self.assertEqual(events[-1]["kind"], "done")

    def test_rejected_cloud_answer_is_rewritten_once(self) -> None:
        packed = {"notes": "要点", "sources": []}
        drafts = [
            ({"ok": False, "text": "999金", "error": "", "bad": ["999"]}, iter(["999金"])),
            ({"ok": True, "text": "20金", "error": "", "bad": []}, iter(["20金"])),
        ]
        with (
            mock.patch.object(ai.chat_model, "unavailable", return_value=""),
            mock.patch.object(ai.chat_model, "provider", return_value="cloud"),
            mock.patch.object(ai, "_retrieve", return_value=packed),
            mock.patch.object(ai, "_model_answer_stream", side_effect=drafts) as asked,
        ):
            events = list(ai.stream_answer("防风草种子多少钱"))
        self.assertEqual([event["text"] for event in events if event["kind"] == "replace"], ["20金"])
        self.assertEqual(asked.call_args_list[1].args[2], ["999"])
        self.assertEqual(events[-1]["kind"], "done")

    def test_accepted_answer_is_kept(self) -> None:
        events = _events(True, "南瓜是秋季的。")
        self.assertNotIn("replace", [event["kind"] for event in events])


if __name__ == "__main__":
    unittest.main()
