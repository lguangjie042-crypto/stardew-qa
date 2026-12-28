from __future__ import annotations

import unittest

from app.db import connect, init_db
from app.wiki import get_page_by_title
from app.wiki_structure import parse_wiki_structure

_FIELDS = ("sell_price", "sell_price_silver", "sell_price_gold", "sell_price_iridium")


class SellPriceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def _prices(self, title: str) -> tuple:
        page = get_page_by_title(title)
        if not page:
            raise unittest.SkipTest(f"本地库里没有 {title}")
        conn = connect()
        html = conn.execute(
            "SELECT html FROM wiki_pages WHERE pageid=?", (page["pageid"],)
        ).fetchone()["html"]
        stored = {
            row["field"]: row["value"]
            for row in conn.execute(
                "SELECT field, value FROM wiki_facts WHERE pageid=?", (page["pageid"],)
            )
        }
        conn.close()
        facts = parse_wiki_structure(html)["facts"]
        # 库里存的要和重新解析的一致，防止改了解析却没重建。
        self.assertEqual([stored.get(f) for f in _FIELDS], [facts.get(f) for f in _FIELDS])
        return tuple(facts.get(field) for field in _FIELDS)

    def test_thousands_separator(self) -> None:
        self.assertEqual(self._prices("传说之鱼"), ("5000", "6250", "7500", "10000"))
        self.assertEqual(self._prices("绯红鱼"), ("1500", "1875", "2250", "3000"))

    def test_four_qualities(self) -> None:
        self.assertEqual(self._prices("草莓"), ("120", "150", "180", "240"))

    def test_truffle_is_not_read_as_truffle_oil(self) -> None:
        self.assertEqual(self._prices("松露")[0], "625")
        self.assertEqual(self._prices("松露油"), ("1065", None, None, None))


if __name__ == "__main__":
    unittest.main()
