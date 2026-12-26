from __future__ import annotations

import re
import unittest

from app.db import connect, init_db
from app.wiki import get_page_by_title


def _facts(title: str) -> dict[str, str]:
    page = get_page_by_title(title)
    if not page:
        raise unittest.SkipTest(f"本地库里没有 {title}")
    conn = connect()
    rows = conn.execute(
        "SELECT field, value FROM wiki_facts WHERE pageid=?",
        (page["pageid"],),
    ).fetchall()
    conn.close()
    return {row["field"]: row["value"] for row in rows}


def _first_gold(text: str) -> int | None:
    if not text or "不出售" == text.strip():
        return None
    if "~" in text or "～" in text:
        return None
    match = re.search(r"(\d[\d,]*)", text.replace(",", ""))
    if not match:
        return None
    value = int(match.group(1).replace(",", ""))
    return value if value > 0 else None


def _other_gold(text: str) -> int | None:
    raw = text or ""
    if any(mark in raw for mark in ("煤炭", "核桃", "齐先生", "宝石")):
        return None
    if "金" not in raw and re.search(r"[（(]\d+[）)]", raw) and "：" not in raw and ":" not in raw:
        return None
    return _first_gold(raw)


def _seed_buy_price(facts: dict[str, str]) -> tuple[int, str] | None:
    for field in ("杂货店", "绿洲", "Joja超市", "购买价格"):
        price = _first_gold(facts.get(field) or "")
        if price:
            return price, field
    other = _other_gold(facts.get("其他") or "")
    if other:
        return other, "其他"
    return None


def _spring_seed_rows() -> list[tuple[str, int, str]]:
    conn = connect()
    pages = conn.execute(
        """
        SELECT p.pageid, p.title
        FROM wiki_pages p
        WHERE p.title LIKE '%种子'
           OR p.title LIKE '%球茎'
           OR p.title IN ('稻苗', '咖啡豆')
        """
    ).fetchall()
    rows: list[tuple[str, int, str]] = []
    for page in pages:
        facts = {
            row["field"]: row["value"]
            for row in conn.execute(
                "SELECT field, value FROM wiki_facts WHERE pageid=?",
                (page["pageid"],),
            )
        }
        season = facts.get("season") or facts.get("季节") or ""
        named_seasons = [name for name in ("春季", "夏季", "秋季", "冬季") if name in season]
        if "春季" not in season and not (
            not named_seasons and ("所有" in season or "任意" in season)
        ):
            continue
        bought = _seed_buy_price(facts)
        if not bought:
            continue
        rows.append((page["title"], bought[0], bought[1]))
    conn.close()
    return rows


class WikiQueryPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_spring_seed_compare_keeps_seed_and_price_not_just_season(self) -> None:
        from app.wiki_query import understand_question

        plan = understand_question("春季最贵的种子是什么")
        self.assertEqual(plan.seasons, ["春季"])
        self.assertIn("种子", plan.kinds)
        self.assertEqual(plan.compare, "max")
        self.assertEqual(plan.metric, "buy_price")
        self.assertNotIn("春季", plan.subject_titles)

    def test_similar_questions_produce_different_plans(self) -> None:
        from app.wiki_query import understand_question

        spring_seed = understand_question("春季最贵的种子是什么")
        summer_crop = understand_question("夏季最便宜的作物是什么")
        ocean_fish = understand_question("海里最贵的鱼是什么")
        self.assertEqual(summer_crop.seasons, ["夏季"])
        self.assertIn("作物", summer_crop.kinds)
        self.assertEqual(summer_crop.compare, "min")
        self.assertEqual(summer_crop.metric, "sell_price")
        self.assertIn("鱼", ocean_fish.kinds)
        self.assertTrue(ocean_fish.places)
        self.assertEqual(ocean_fish.compare, "max")
        self.assertNotEqual(spring_seed.kinds, summer_crop.kinds)
        self.assertNotEqual(spring_seed.seasons, summer_crop.seasons)

    def test_season_page_stays_subject_when_question_is_about_the_season(self) -> None:
        from app.wiki_query import understand_question

        plan = understand_question("春季是什么")
        self.assertIn("春季", plan.subject_titles)
        self.assertIsNone(plan.compare)
        self.assertEqual(plan.kinds, [])


class WikiQueryNotesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    def test_spring_seed_notes_include_shop_prices_without_writing_the_answer(self) -> None:
        from app.wiki_query import notes_for_model

        rows = _spring_seed_rows()
        self.assertGreaterEqual(len(rows), 3)
        top = max(price for _title, price, _shop in rows)
        winners = {title for title, price, _shop in rows if price == top}

        packed = notes_for_model("春季最贵的种子是什么")
        self.assertIsNotNone(packed)
        notes = packed.get("notes") or ""
        self.assertIn("春季种子", notes)
        self.assertTrue(any(name in notes for name in winners), notes)
        self.assertIn(str(top), notes)
        self.assertNotIn("最贵的是", notes)
        self.assertNotIn("第一个季节", notes)

    def test_named_seed_notes_stay_on_that_seed_page(self) -> None:
        from app.wiki_query import notes_for_model

        facts = _facts("防风草种子")
        shop = _first_gold(facts.get("杂货店") or "")
        self.assertEqual(shop, 20)
        packed = notes_for_model("防风草种子多少钱")
        self.assertIsNotNone(packed)
        notes = packed.get("notes") or ""
        self.assertIn("防风草种子", notes)
        self.assertIn("20", notes)
        titles = {item.get("title") for item in packed.get("sources") or []}
        self.assertEqual(titles, {"防风草种子"})

    def test_season_notes_read_the_season_page(self) -> None:
        from app.wiki_query import notes_for_model

        packed = notes_for_model("春季是什么")
        self.assertIsNotNone(packed)
        notes = packed.get("notes") or ""
        self.assertIn("【春季】", notes)
        titles = {item.get("title") for item in packed.get("sources") or []}
        self.assertIn("春季", titles)

    def test_current_question_does_not_borrow_previous_question(self) -> None:
        from app.wiki_query import notes_for_model

        packed = notes_for_model(
            "那夏天呢",
            history=[{"q": "春季最贵的种子是什么", "a": "上一轮"}],
        )
        self.assertIsNone(packed)


if __name__ == "__main__":
    unittest.main()
