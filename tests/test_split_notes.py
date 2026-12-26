from __future__ import annotations

import unittest

from app.db import init_db
from app.wiki_query import notes_for_model


def _notes(question: str) -> str:
    return (notes_for_model(question) or {}).get("notes") or ""


class PriceNotesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_how_much_means_buying(self) -> None:
        notes = _notes("防风草种子多少钱")
        self.assertIn("购买价：杂货店 20金", notes)
        self.assertNotIn("售出价", notes)

    def test_selling_words_switch_to_sell_price(self) -> None:
        for question in ("防风草种子卖多少钱", "防风草种子放出货箱多少钱", "防风草种子出售价格"):
            notes = _notes(question)
            self.assertIn("售出价：普通 10金", notes, question)
            self.assertNotIn("购买价", notes, question)

    def test_goods_priced_only_in_shop_tables(self) -> None:
        self.assertIn("200金", _notes("花束多少钱"))
        self.assertIn("50金", _notes("干草多少钱"))
        self.assertIn("4,000金", _notes("鸡舍要多少钱"))

    def test_longer_goods_name_wins(self) -> None:
        notes = _notes("大鸡舍多少钱")
        self.assertIn("10,000金", notes)
        self.assertNotIn(" 4,000金", notes)
        self.assertNotIn("10,000金 木材 （450）", _notes("畜棚第一次升级要多少钱"))

    def test_no_shop_falls_back_to_labelled_sell_price(self) -> None:
        notes = _notes("草莓多少钱")
        self.assertIn("资料里没有购买价", notes)
        self.assertIn("铱星 240金", notes)


class GiftNotesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_only_the_asked_tier(self) -> None:
        liked = _notes("阿比盖尔喜欢什么礼物")
        self.assertIn("石英", liked)
        self.assertNotIn("紫水晶", liked)
        loved = _notes("阿比盖尔最爱什么礼物")
        self.assertIn("紫水晶", loved)
        self.assertNotIn("石英", loved)
        self.assertIn("野山葵", _notes("阿比盖尔不喜欢什么礼物"))

    def test_hated_includes_universal_list_without_exceptions(self) -> None:
        hated = _notes("阿比盖尔讨厌什么礼物")
        for name in ("粘土", "冬青树", "海草", "红蘑菇"):
            self.assertIn(name, hated)
        self.assertNotIn("、糖、", hated)
        self.assertIn("、糖、", _notes("海莉讨厌什么礼物"))
        self.assertNotIn("红蘑菇", _notes("潘妮讨厌什么礼物"))


if __name__ == "__main__":
    unittest.main()
