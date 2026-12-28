from __future__ import annotations

import unittest

from app.db import init_db
from app.rag import sticks_to_source

_PUMPKIN = "【南瓜】\n季节：秋季\nsell_price：320\n成熟需：13天"
_SEEDS = "【草莓种子】\n购买价：复活节 100金\n\n【防风草种子】\n购买价：杂货店 20金"


class SticksToSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_short_or_reworded_answers_are_kept(self) -> None:
        self.assertTrue(sticks_to_source("秋季", _PUMPKIN, "南瓜是哪个季节的"))
        self.assertTrue(
            sticks_to_source("它要等到秋季才会成熟，大约两周不到就能收了", _PUMPKIN, "南瓜是哪个季节的")
        )

    def test_unknown_number_or_name_is_dropped(self) -> None:
        self.assertFalse(sticks_to_source("售价 999 金", _PUMPKIN, "南瓜卖多少钱"))
        self.assertFalse(sticks_to_source("可以找阿比盖尔买", _PUMPKIN, "南瓜在哪买"))
        self.assertFalse(sticks_to_source("", _PUMPKIN, "南瓜卖多少钱"))

    def test_rounding_and_area_are_not_made_up(self) -> None:
        self.assertTrue(sticks_to_source("每天约 12 金", "每日收益 ≈11.67金/天", "种什么赚钱"))
        self.assertFalse(sticks_to_source("每天约 13 金", "每日收益 ≈11.67金/天", "种什么赚钱"))
        self.assertTrue(sticks_to_source("一共 120 块地", "有 10×12 块土地", "温室能种多少"))

    def test_seed_of_a_known_crop_and_list_numbers_are_kept(self) -> None:
        self.assertTrue(sticks_to_source("种南瓜种子", _PUMPKIN, "南瓜怎么种"))
        self.assertTrue(sticks_to_source("步骤：7. 秋季播种；8. 等 13 天", _PUMPKIN, "南瓜怎么种"))

    def test_number_format_does_not_matter(self) -> None:
        self.assertTrue(sticks_to_source("4000金", "建造成本：4,000", "鸡舍多少钱"))
        self.assertTrue(sticks_to_source("下午5点关门", "开放时间：09:00 - 17:00", "几点关门"))

    def test_calculated_total_needs_a_calculation_question(self) -> None:
        asked = "一个草莓种子和一个防风草种子一共多少钱"
        self.assertTrue(sticks_to_source("一共 120 金", _SEEDS, asked))
        self.assertFalse(sticks_to_source("一共 50 金", _SEEDS, asked))
        self.assertFalse(sticks_to_source("120 金", _SEEDS, "防风草种子多少钱"))
        self.assertTrue(sticks_to_source("100金", _SEEDS, "买5个防风草种子要多少钱"))


if __name__ == "__main__":
    unittest.main()
