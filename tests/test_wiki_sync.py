from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest import mock

import httpx

from app import wiki, wiki_sync
from tests.site_case import SiteCase

BODY = "这是一段足够长的正文，用来通过最短长度的检查。" * 4


class FakeWiki:
    """假的官方 Wiki：每个条目有版本号，可以指定哪些下载不了。"""

    def __init__(self, count: int) -> None:
        self.versions = {f"条目{n}": n * 10 for n in range(1, count + 1)}
        self.broken: set[str] = set()
        self.blocked = False
        self.parsed: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.blocked:
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
        ask = request.url.params
        ids = {title: n for n, title in enumerate(self.versions, 1)}
        if ask["action"] == "query":
            pages = {
                str(ids[t]): {"pageid": ids[t], "title": t, "lastrevid": self.versions[t]}
                for t in ask["titles"].split("|")
                if t in ids
            }
            return httpx.Response(200, json={"query": {"pages": pages}})
        title = ask["page"]
        self.parsed.append(title)
        if title in self.broken:
            return httpx.Response(502, text="坏了")
        html = f'<div class="mw-parser-output"><p>{title} 第 {self.versions[title]} 版。{BODY}</p></div>'
        parse = {"title": title, "pageid": ids[title], "displaytitle": title, "text": {"*": html}}
        return httpx.Response(200, text=json.dumps({"parse": parse}))


class WikiSyncTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.wiki = FakeWiki(25)
        self.groups = Path(self._folder.name) / "groups.json"
        for patch in (
            mock.patch.object(wiki, "_client", lambda: httpx.Client(transport=httpx.MockTransport(self.wiki))),
            mock.patch.object(wiki, "load_core_titles", return_value=[]),
            mock.patch.object(wiki, "collect_group_map", side_effect=self.list_groups),
            mock.patch.object(wiki, "GROUPS_FILE", self.groups),
            mock.patch.object(wiki, "_groups_cache", {}),
            mock.patch.object(wiki.time, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(wiki.clear_title_cache)

    def list_groups(self, client) -> dict:
        client.get(wiki.WIKI_API, params={"action": "query", "titles": "条目1"})
        return {title: "其他" for title in self.wiki.versions}

    def test_only_changed_pages_are_downloaded_again(self) -> None:
        self.assertIn("更新了 25 条", wiki_sync.run())
        self.assertIsNotNone(wiki.last_sync())
        self.wiki.parsed.clear()
        self.assertIn("已经是最新", wiki_sync.run())
        self.assertEqual(self.wiki.parsed, [])
        self.wiki.versions["条目7"] = 999
        self.assertIn("更新了 1 条", wiki_sync.run())
        self.assertEqual(self.wiki.parsed, ["条目7"])
        self.assertIn("第 999 版", self.rows("SELECT body FROM wiki_pages WHERE title='条目7'")[0]["body"])

    def test_one_bad_page_is_picked_up_next_time(self) -> None:
        self.wiki.broken = {"条目3"}
        self.assertIn("1 条没下载下来", wiki_sync.run())
        self.assertIsNone(wiki.last_sync())
        self.wiki.broken.clear()
        self.wiki.parsed.clear()
        self.assertIn("更新了 1 条", wiki_sync.run())
        self.assertEqual(self.wiki.parsed, ["条目3"])

    def test_interrupted_download_keeps_what_it_has(self) -> None:
        self.wiki.broken = {f"条目{n}" for n in range(13, 26)}
        with self.assertRaisesRegex(wiki_sync.SyncError, "已经存下 12 条"):
            wiki_sync.run()
        self.assertEqual(len(self.rows("SELECT * FROM wiki_pages")), 12)

    def test_human_check_stops_at_once_and_changes_nothing(self) -> None:
        wiki_sync.run()
        before = self.groups.read_text(encoding="utf-8")
        self.wiki.blocked = True
        with self.assertRaisesRegex(wiki_sync.SyncError, "真人验证"):
            wiki_sync.run()
        self.assertEqual(self.groups.read_text(encoding="utf-8"), before)
        self.assertEqual(len(self.rows("SELECT * FROM wiki_pages")), 25)

    def test_button_runs_in_the_background_for_admins_only(self) -> None:
        admin, other = self.client("203.0.113.1"), self.client("203.0.113.2")
        self.register(admin, "站长")
        self.register(other, "路人")
        self.sql("UPDATE users SET role='admin' WHERE id=1")
        self.wiki.blocked = True
        self.assertEqual(other.get("/api/wiki/sync").status_code, 403)
        self.assertIn("forbidden", other.post("/wiki/sync").headers["location"])
        self.assertEqual(admin.post("/wiki/sync").status_code, 303)
        for _ in range(100):
            if not admin.get("/api/wiki/sync").json()["running"]:
                break
            threading.Event().wait(0.02)
        self.addCleanup(wiki_sync._state.update, error="")
        self.assertIn("真人验证", admin.get("/wiki").text)
        self.assertNotIn("真人验证", other.get("/wiki").text)
