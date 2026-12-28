from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from app import ai, chat_model, db

NOTES = "南瓜：秋季作物，13 天成熟。"
KEY = "sk-test-only"


class FakeCloud(BaseHTTPRequestHandler):
    """按顺序执行 server.plan 里的回复；每个回复是（状态码, 正文行）。"""

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, self.headers["Authorization"], json.loads(body)))
        status, lines = self.server.plan.pop(0)
        self.send_response(status)
        self.end_headers()
        self.wfile.write("\n\n".join(lines).encode() + b"\n\n")

    def log_message(self, *args) -> None:
        pass


def words(*texts: str, end: str = "stop", done: bool = True) -> tuple[int, list[str]]:
    events = [{"choices": [{"delta": {"content": text}, "finish_reason": None}]} for text in texts]
    if end:
        events.append({"choices": [{"delta": {}, "finish_reason": end}]})
    lines = ["data: " + json.dumps(event, ensure_ascii=False) for event in events]
    return 200, lines + (["data: [DONE]"] if done else [])


def failure(status: int, code: str) -> tuple[int, list[str]]:
    return status, [json.dumps({"error": {"code": code, "message": "用户问的原话"}}, ensure_ascii=False)]


class CloudTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCloud)
        self.server.plan, self.server.seen = [], []
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.addCleanup(setattr, db, "_DB_FILE", db._DB_FILE)
        db._DB_FILE = Path(folder.name) / "test.db"
        db.init_db()
        for patch in (
            mock.patch.dict(
                os.environ,
                {
                    "CHAT_PROVIDER": "cloud",
                    "CLOUD_API_KEY": KEY,
                    "CLOUD_BASE_URL": f"http://127.0.0.1:{self.server.server_address[1]}/compatible-mode/v1/",
                    "CLOUD_MODEL": "",
                },
            ),
            mock.patch.object(chat_model.time, "sleep"),
            mock.patch.object(ai, "answer_cache", mock.Mock(find=lambda *_: "")),  # 不读写真的数据库
            mock.patch.object(ai, "_retrieve", return_value={"notes": NOTES, "sources": [{"title": "南瓜"}]}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, *plan, question: str = "南瓜几天成熟", history=None) -> dict:
        self.server.plan[:] = plan
        return ai.answer_question(question, history=history)

    def test_answer_and_request(self) -> None:
        history = [{"q": "上一句问题", "a": "上一句回答"}]
        reply = self.ask(words("南瓜 ", "13 天成熟。"), history=history)
        self.assertEqual((reply["answer"], reply["mode"]), ("南瓜 13 天成熟。", "cloud"))
        self.assertEqual(reply["sources"], [{"title": "南瓜"}])
        path, auth, body = self.server.seen[0]
        self.assertEqual((path, auth), ("/compatible-mode/v1/chat/completions", f"Bearer {KEY}"))
        self.assertEqual((body["model"], body["enable_thinking"], body["stream"]), ("qwen3.8-flash", False, True))
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn(NOTES, body["messages"][1]["content"])
        self.assertIn("南瓜几天成熟", body["messages"][1]["content"])
        self.assertNotIn("上一句", json.dumps(body, ensure_ascii=False))

    def test_made_up_number_is_refused(self) -> None:
        reply = self.ask(words("南瓜 28 天成熟。"))
        self.assertEqual(reply["mode"], "off")
        self.assertNotIn("28", reply["answer"])

    def test_busy_server_is_retried_once(self) -> None:
        self.assertEqual(self.ask(failure(429, "limit_requests"), words("13 天成熟。"))["mode"], "cloud")
        reply = self.ask(failure(503, "ServiceUnavailable"), failure(503, "ServiceUnavailable"))
        self.assertEqual((reply["answer"], reply["mode"]), (chat_model.BUSY, "off"))
        self.assertEqual(len(self.server.seen), 4)

    def test_bad_key_or_unpaid_is_not_retried_and_stays_private(self) -> None:
        for status, code in ((401, "invalid_api_key"), (400, "Arrearage"), (403, "AllocationQuota.FreeTierOnly"), (403, "insufficient_quota")):
            self.server.seen.clear()
            with self.assertLogs(chat_model.log, "ERROR") as logs:
                reply = self.ask(failure(status, code))
            told = chat_model.BUSY if status == 401 else chat_model.NO_QUOTA
            self.assertEqual((reply["answer"], len(self.server.seen)), (told, 1), code)
            self.assertIn(code, "".join(logs.output))
            self.assertNotIn(KEY, "".join(logs.output))
            self.assertNotIn("用户问的原话", "".join(logs.output))

    def test_quota_notice_stays_until_the_model_answers_again(self) -> None:
        self.ask(failure(401, "invalid_api_key"))
        self.assertFalse(chat_model.quota_out())
        self.ask(failure(403, "insufficient_quota"))
        self.assertTrue(chat_model.quota_out())
        self.ask(words("13 天成熟。"))
        self.assertFalse(chat_model.quota_out())

    def test_quota_is_rechecked_now_and_then(self) -> None:
        chat_model.recheck_quota()  # 额度没问题时不去试
        self.ask(failure(403, "insufficient_quota"))
        chat_model.recheck_quota()  # 刚确认过，也不去试
        self.assertEqual(len(self.server.seen), 1)
        with mock.patch.object(chat_model, "QUOTA_RECHECK", 0):
            self.server.plan[:] = [failure(403, "insufficient_quota"), words("好", end="length")]
            chat_model.recheck_quota()
            self.assertTrue(chat_model.quota_out())
            chat_model.recheck_quota()
        self.assertFalse(chat_model.quota_out())
        self.assertEqual(self.server.seen[-1][2]["max_completion_tokens"], 1)

    def test_blocked_content_has_its_own_message(self) -> None:
        self.assertIn("换个说法", self.ask(failure(400, "data_inspection_failed"))["answer"])
        status, lines = words("南瓜", end="", done=False)
        midway = (status, [*lines, "data: " + failure(200, "DataInspectionFailed")[1][0]])
        self.assertIn("换个说法", self.ask(midway)["answer"])

    def test_broken_stream_is_not_shown_as_an_answer(self) -> None:
        for plan in (words("南瓜 13", end="", done=False), (200, ["data: {坏掉的"]), (200, [])):
            reply = self.ask(plan)
            self.assertEqual((reply["answer"], reply["mode"]), (chat_model.BUSY, "off"))

    def test_unfinished_settings_never_send_the_key(self) -> None:
        for name, value in (
            ("CLOUD_API_KEY", ""),
            ("CLOUD_BASE_URL", ""),
            ("CLOUD_BASE_URL", "http://example.com/v1"),
            ("CLOUD_BASE_URL", "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"),
        ):
            with mock.patch.dict(os.environ, {name: value}):
                self.assertEqual(self.ask()["answer"], chat_model.BUSY, value)
        self.assertEqual(self.server.seen, [])

    def test_connect_timeout_is_retried_once(self) -> None:
        with (
            mock.patch.object(chat_model._http, "stream", side_effect=chat_model.httpx.ConnectTimeout("慢")) as sent,
            mock.patch.object(chat_model.time, "sleep"),
        ):
            self.assertEqual(self.ask()["answer"], chat_model.BUSY)
        self.assertEqual(sent.call_count, 2)

    def test_unreachable_server(self) -> None:
        with mock.patch.dict(os.environ, {"CLOUD_BASE_URL": "http://127.0.0.1:1/v1"}):
            self.assertEqual(self.ask()["answer"], chat_model.BUSY)


class LocalTest(unittest.TestCase):
    def test_local_model_is_the_default(self) -> None:
        for value in ("", "ollama", "写错了"):
            with mock.patch.dict(os.environ, {"CHAT_PROVIDER": value}):
                self.assertEqual(chat_model.provider(), "ollama")


if __name__ == "__main__":
    unittest.main()
