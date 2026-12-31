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

    def test_answers_in_the_middle_of_other_pages_are_found(self) -> None:
        for question, facts in (
            ("离婚要多少钱", ("50,000",)),
            ("美人鱼吊坠多少钱", ("5,000", "老水手")),
            ("骷髅钥匙怎么获得", ("120",)),
            ("马笛怎么获得", ("齐先生的核桃房", "50 齐钻")),
            ("金色核桃一共有多少个", ("130",)),
            ("蟹笼在海里能抓到什么", ("龙虾", "牡蛎", "鸟蛤")),
            ("传说之鱼怎么钓", ("5格",)),
            ("冬天能种什么作物", ("纤维种子", "齐豆", "霜瓜")),
            ("铱锭怎么做", ("铱矿石（5）", "8小时")),
            ("潜水艇怎么坐", ("17:00至23:00", "1,000")),
            ("蓝鸡怎么获得", ("1/4",)),
        ):
            with self.subTest(question):
                notes = _notes(question)
                for fact in facts:
                    self.assertIn(fact, notes)

    def test_upgrade_price_is_not_the_price_of_a_new_building(self) -> None:
        notes = _notes("鸡舍升级要多少钱")
        self.assertIn("第一次升级成大鸡舍：10,000金", notes)
        self.assertNotIn("4,000", notes)
        self.assertIn("第一次升级成大畜棚：12,000金", _notes("畜棚升级需要什么"))
        self.assertIn("4,000", _notes("鸡舍要多少钱"))

    def test_best_crop_says_when_the_seed_can_be_bought(self) -> None:
        notes = _notes("第一年春天种什么最赚钱")
        self.assertIn("要等到春季13日的复活节才能买种子", _row(notes, "草莓"))
        self.assertIn("先修好巴士", _row(notes, "大黄"))
        self.assertIn("不用等的作物里，最赚钱的是土豆", notes)
        self.assertIn("第一句写最赚钱的是草莓", notes)
        # 点名比较两种作物时，不用再推荐别的。
        self.assertNotIn("不用等的作物里", _notes("草莓和蓝莓哪个更赚钱"))

    def test_ranking_gives_one_figure_for_potatoes(self) -> None:
        row = _row(_notes("第一年春天种什么最赚钱"), "土豆")
        self.assertIn("8.33金/天（有时会多收", row)
        self.assertNotIn("5.0金/天", row)
        # 只问土豆时，两个数都给，并说清楚差别。
        self.assertIn("5.0金/天（每次只收1个时）", _row(_notes("土豆的收益是多少"), "土豆"))

    def test_no_money_at_the_start_is_about_earning(self) -> None:
        for question in ("刚开局没钱咋整", "开局没钱怎么办？", "新手怎么赚钱"):
            with self.subTest(question):
                notes = _notes(question)
                self.assertIn("15 个防风草种子", notes)
                self.assertIn("土豆；每日收益 8.33金/天", notes)
                for word in ("送礼", "发礼物", "鼠标", "草莓"):
                    self.assertNotIn(word, notes)
        broke = _notes("没钱了怎么办")
        self.assertIn("春季：土豆；", broke)
        self.assertNotIn("夏季：土豆", broke)
        self.assertNotIn("夏季：葡萄", broke)
        self.assertIn("秋季：葡萄", broke)
        self.assertNotIn("存档", broke)
        self.assertNotIn("400金", broke.split("\n\n")[0])
        self.assertIn("第一句写最赚钱的是杨桃（夏季种）", _notes("怎么赚钱"))
        for question in ("新手怎么养鸡赚钱", "新手怎么种草莓赚钱", "没钱买背包怎么办"):
            with self.subTest(question):
                self.assertNotIn("第一笔钱", _notes(question))

    def test_animal_income_lists_facts_without_a_ranking(self) -> None:
        notes = _notes("养什么动物最赚钱")
        self.assertIn("Wiki 没有给动物排名", notes)
        for name, facts in (
            ("猪", ("16,000金", "高级畜棚", "松露 625金，做成松露油卖 1065金", "不会生产松露")),
            ("牛", ("1,500金", "牛奶 125金，做成奶酪卖 230金", "每天生产一次")),
            ("山羊", ("4,000金", "每两天")),
            ("绵羊", ("动物毛 340金，做成布料卖 470金", "每三天")),
            ("鸵鸟", ("不能直接买", "蛋黄酱（共10份）卖 1900金")),
        ):
            for fact in facts:
                self.assertIn(fact, _row(notes, name))
        two = _notes("牛和猪哪个更赚钱")
        self.assertTrue(_row(two, "牛") and _row(two, "猪"))
        self.assertFalse(_row(two, "鸡"))
        self.assertNotIn("农场动物的收入", _notes("牛奶做成奶酪划算吗"))

    def test_best_fish_is_sorted_and_legends_are_separate(self) -> None:
        notes = _notes("钓什么鱼最赚钱")
        usual, _mark, legends = notes.partition("每个玩家每种只能钓一次")
        self.assertLess(usual.index("岩浆鳗鱼"), usual.index("冰柱鱼"))
        self.assertNotIn("传说之鱼；", usual)
        self.assertIn("传说之鱼；", legends)
        spring = _notes("春天在海里钓什么鱼最赚钱")
        self.assertIn("比目鱼", spring)
        self.assertNotIn("河豚", spring)

    def test_misspelled_villager_name(self) -> None:
        self.assertIn("骨笛", _notes("阿比盖儿喜欢什么礼物"))
        self.assertIn("黑曜石", _notes("塞巴斯提安最爱什么礼物"))
        self.assertIn("20金", _notes("防风草种籽多少钱"))

    def test_animal_price_names_the_shop(self) -> None:
        self.assertIn("玛妮的牧场 800金", _notes("鸡要多少钱"))
        self.assertIn("1,500金", _notes("奶牛多少钱"))

    def test_liked_gifts_include_what_everyone_likes(self) -> None:
        notes = _notes("阿比盖尔喜欢什么礼物")
        self.assertIn("石英", notes)
        self.assertIn("所有普遍喜欢的礼物（除了蔬菜）", notes)

    def test_questions_outside_the_wiki_get_no_notes(self) -> None:
        for question in ("怎么写论文", "怎么炒股", "给我写一个贪吃蛇代码", "那夏天呢"):
            with self.subTest(question):
                self.assertIsNone(notes_for_model(question))
        self.assertIn("不确定雕像", _notes("怎么洗点换职业"))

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

    def test_lists_kept_in_tables_are_counted(self) -> None:
        for question, total in (
            ("有多少种水果？", "27 种水果"),
            ("水果有哪些", "27 种水果"),
            ("星露谷一共有几种蔬菜", "26 种蔬菜"),
            ("有多少种花", "8 种花"),
            ("有多少种果树", "8 种果树"),
            ("有多少种矿物", "53 种矿物"),
            ("有多少种古物", "42 种古物"),
            ("有多少种武器", "62 种武器"),
            ("有多少种肥料呢？", "10 种肥料"),
            ("有多少个节日", "12 种节日"),
            ("春季有哪些节日", "3 种春季的节日"),
            ("冬天有多少种水果", "5 种冬季的水果"),
        ):
            with self.subTest(question):
                self.assertIn(f"一共列出 {total}", _notes(question))
        fruit = _notes("有多少种水果？")
        self.assertIn("上古水果、苹果", fruit)
        self.assertNotIn("农耕人", fruit)
        self.assertIn("列出 34 位能提升好感度的居民，另有 12 位", _notes("有多少村民"))

    def test_total_is_not_given_when_the_question_is_narrower(self) -> None:
        for question in ("水果沙拉有多少能量", "阿比盖尔喜欢哪些水果", "姜岛有多少种水果", "水果多少钱", "什么动物最赚钱"):
            with self.subTest(question):
                self.assertNotIn("一共列出", _notes(question))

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
