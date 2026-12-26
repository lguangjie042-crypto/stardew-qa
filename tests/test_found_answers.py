from __future__ import annotations

import unittest

from app.db import init_db
from app.wiki import expand_question_aliases
from app.wiki_query import notes_for_model


def _notes(question: str) -> str:
    return (notes_for_model(question) or {}).get("notes", "")


def _row(notes: str, name: str) -> str:
    return next((line for line in notes.splitlines() if line.startswith(f"{name}；")), "")


class FoundAnswersTest(unittest.TestCase):
    """答案 Wiki 里有，要点里就要有。"""

    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_opening_paragraph_is_included(self) -> None:
        self.assertIn("五彩碎片带到卡利科沙漠中的三根柱子处", _notes("银河剑怎么获得"))
        self.assertIn("需要头骨钥匙才能进入", _notes("骷髅洞穴怎么进"))

    def test_opening_hours_of_a_person_are_those_of_the_shop(self) -> None:
        for question, shop, hours in (
            ("克林特几点开门", "铁匠铺", "9:00至16:00"),
            ("罗宾几点关门", "木匠的商店", "上午9:00至下午5:00"),
            ("皮埃尔星期几不营业", "皮埃尔的杂货店", "非营业时间：星期三"),
        ):
            with self.subTest(question):
                notes = _notes(question)
                self.assertIn(f"【{shop}】", notes)
                self.assertIn(hours, notes)
        self.assertIn("冬季 26日", _notes("克林特生日是哪天"))

    def test_horse_is_found_in_stable_page(self) -> None:
        for question in ("马怎么获得", "怎么骑马", "马在哪里买"):
            with self.subTest(question):
                self.assertIn("购买马厩后玩家会获得一匹马", _notes(question))
        for question in ("马龙喜欢什么礼物", "罗马花椰菜怎么种", "马铃薯多少钱"):
            with self.subTest(question):
                self.assertNotIn("马厩", expand_question_aliases(question))

    def test_total_count_comes_from_the_wiki_list(self) -> None:
        self.assertIn("一共列出 47 种农作物", _notes("有多少种农作物"))
        fish = _notes("有多少种鱼")
        self.assertIn("一共列出 71 种鱼", fish)
        self.assertNotIn("水手职业", fish)
        self.assertNotIn("海草", fish)
        self.assertIn("一共", _notes("春天有几种作物").splitlines()[0])

    def test_profit_ranking_uses_wiki_daily_profit(self) -> None:
        notes = _notes("第一年春天种什么最赚钱")
        rows = [line for line in notes.splitlines() if "每日收益 " in line and "；" in line]
        self.assertTrue(rows[0].startswith("草莓；"), rows[0])
        self.assertIn("11.67金/天", rows[0])
        self.assertNotIn("20.83", notes)
        self.assertFalse(_row(notes, "蒜"), "蒜的种子第二年才卖")
        self.assertIn("20.83金/天", _row(_notes("草莓的收益是多少"), "草莓"))

    def test_profit_footnotes_and_seasons(self) -> None:
        notes = _notes("夏天种什么最赚钱")
        self.assertIn("10金/天（未灌溉）、≈14.29金/天（灌溉的）", _row(notes, "芋头"))
        self.assertLess(notes.index("杨桃；"), notes.index("蓝莓；"))
        self.assertLess(notes.index("向日葵；"), notes.index("上古水果；"))
        self.assertFalse(_row(notes, "葡萄"), "葡萄夏天只能采集")
        self.assertTrue(_row(_notes("秋天种什么最赚钱"), "葡萄"))
        self.assertIn("只能在温室", _row(_notes("冬天种什么最赚钱"), "仙人掌果子"))

    def test_what_to_plant_lists_the_season(self) -> None:
        self.assertIn("霜瓜；", _notes("冬天能种什么"))
        self.assertIn("草莓；", _notes("春天可以种哪些"))

    def test_fishing_place_comes_with_conditions(self) -> None:
        notes = _notes("鲶鱼在哪里钓")
        self.assertIn("天气：雨天", notes)
        self.assertIn("把季节、时间和天气也写上", notes)

    def test_other_profit_questions_are_left_alone(self) -> None:
        self.assertNotIn("作物每日收益", _notes("养什么动物最赚钱"))
        self.assertNotIn("作物每日收益", _notes("钓什么鱼最赚钱"))


if __name__ == "__main__":
    unittest.main()
