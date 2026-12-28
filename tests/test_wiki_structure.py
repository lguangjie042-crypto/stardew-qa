from __future__ import annotations

import unittest

from app.db import connect, init_db
from app.wiki import get_page_by_title


def _page_html(title: str) -> tuple[int, str, str]:
    page = get_page_by_title(title)
    if not page:
        raise unittest.SkipTest(f"本地库里没有 {title}")
    conn = connect()
    row = conn.execute(
        "SELECT pageid, html, body FROM wiki_pages WHERE pageid=?",
        (page["pageid"],),
    ).fetchone()
    conn.close()
    return int(row["pageid"]), row["html"] or "", row["body"] or ""


class WikiStructureStorageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_structure_tables_exist(self) -> None:
        conn = connect()
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()
        self.assertIn("wiki_facts", names)
        self.assertIn("wiki_fact_items", names)
        self.assertIn("wiki_sections", names)

    def test_currency_icons_become_words(self) -> None:
        from app.wiki_structure import _sections

        icon = '<span data-sort-value="50"><img alt="Qi Gem.png" src="x.png" />&#32;50</span>'
        html = f"<h2>商品</h2><p>马笛 {icon}</p><h2>说明</h2><p>花费 {icon}个齐钻购买</p>"
        self.assertEqual(
            [" ".join(section["text"].split()) for section in _sections(html)],
            ["马笛 50 齐钻", "花费 50 齐钻购买"],
        )

    def test_parsnip_facts_come_from_infobox(self) -> None:
        from app.wiki_structure import parse_wiki_structure

        _pageid, html, _body = _page_html("防风草")
        parsed = parse_wiki_structure(html)
        facts = parsed["facts"]
        self.assertEqual(facts.get("seed"), "防风草种子")
        self.assertEqual(facts.get("grow_days"), "4")
        self.assertEqual(facts.get("season"), "春季")
        self.assertEqual(facts.get("sell_price"), "35")

        _pageid, html, _body = _page_html("虞美人籽松糕")
        parsed = parse_wiki_structure(html)
        self.assertEqual(parsed["facts"].get("sell_price"), "250")

    def test_abigail_gifts_and_birthday(self) -> None:
        from app.wiki_structure import parse_wiki_structure

        _pageid, html, _body = _page_html("阿比盖尔")
        parsed = parse_wiki_structure(html)
        self.assertIn("秋季", parsed["facts"].get("birthday", ""))
        self.assertIn("13", parsed["facts"].get("birthday", ""))
        self.assertIn("紫水晶", parsed["items"].get("loved_gifts", []))
        self.assertIn("香蕉布丁", parsed["items"].get("loved_gifts", []))
        self.assertIn("石英", parsed["items"].get("liked_gifts", []))
        self.assertNotIn("所有 普遍最爱的礼物", parsed["items"].get("loved_gifts", []))

    def test_sections_skip_toc_history_gallery(self) -> None:
        from app.wiki_structure import parse_wiki_structure

        _pageid, html, _body = _page_html("防风草")
        parsed = parse_wiki_structure(html)
        headings = [item["heading"] for item in parsed["sections"]]
        self.assertIn("生长阶段", headings)
        self.assertIn("送礼", headings)
        qa_headings = [item["heading"] for item in parsed["sections"] if item["use_for_qa"]]
        self.assertNotIn("历史", qa_headings)
        self.assertNotIn("趣闻", qa_headings)

    def test_infobox_keeps_other_labels(self) -> None:
        from app.wiki_structure import parse_wiki_structure

        _pageid, html, _body = _page_html("铁匠铺")
        parsed = parse_wiki_structure(html)
        self.assertIn("开放时间", parsed["facts"])
        self.assertIn("克林特", parsed["facts"].get("居民", ""))

        _pageid, html, _body = _page_html("银河剑")
        parsed = parse_wiki_structure(html)
        self.assertEqual(parsed["facts"].get("类型"), "剑")
        self.assertIn("60-80", parsed["facts"].get("伤害", ""))

    def test_store_does_not_change_display_html(self) -> None:
        from app.wiki_structure import store_page_structure

        pageid, html, body = _page_html("防风草")
        store_page_structure(pageid, html)
        conn = connect()
        row = conn.execute(
            "SELECT html, body FROM wiki_pages WHERE pageid=?",
            (pageid,),
        ).fetchone()
        price = conn.execute(
            "SELECT value FROM wiki_facts WHERE pageid=? AND field='sell_price'",
            (pageid,),
        ).fetchone()
        conn.close()
        self.assertEqual(row["html"], html)
        self.assertEqual(row["body"], body)
        self.assertEqual(price["value"], "35")


if __name__ == "__main__":
    unittest.main()
