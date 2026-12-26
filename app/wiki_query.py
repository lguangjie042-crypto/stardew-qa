"""按问句检索结构化 Wiki 资料，只交出要点，不直接写答案。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .db import connect
from .wiki import _headed_tables, _table_records, pages_mentioned_in, search_wiki

_SEASON_PAGES = ("春季", "夏季", "秋季", "冬季")
_KIND_HUBS = {"种子", "农作物", "作物", "鱼", "鱼类", "村民", "居民", "树苗", "果树"}
_SEED_EXTRAS = {"稻苗", "咖啡豆"}
_BUY_FIELDS = ("杂货店", "绿洲", "Joja超市", "购买价格")
_PRICE_WORDS = ("多少钱", "多少金", "价格", "售价", "多贵", "卖多少", "卖价")
_SELL_WORDS = ("卖", "售价", "售出", "出售", "出货箱")
# 花束、干草、鸡舍这类信息栏里没有价格的物品，购买价写在商店页的货物表里。
_SHOP_PAGES = (
    "皮埃尔的杂货店", "木匠的商店", "玛妮的牧场", "鱼店", "探险家公会", "绿洲",
    "星之果实酒吧", "哈维的诊所", "矮人", "Joja超市",
)
_FIRST_SHOP = "没写商店时用第一个。"
_SHOP_PRICE_HEADERS = ("价格", "花费", "购买价格", "买入价")
_PLACE_FILTERS: tuple[tuple[tuple[str, ...], tuple[str, ...], str], ...] = (
    (("海里", "海洋", "海边", "海滩", "码头"), ("海洋", "海里", "海鱼", "深海", "海底", "海中", "海边"), "海里"),
    (("河里", "河流", "河边", "河鱼"), ("河流", "河里", "河鱼"), "河里"),
    (("湖里", "湖泊", "湖边", "湖鱼"), ("湖泊", "湖里", "池鱼", "深山湖泊"), "湖里"),
    (("淡水",), ("淡水", "河流", "河里", "湖泊", "湖里"), "淡水"),
    (("矿井", "矿山", "矿洞"), ("矿井",), "矿井"),
    (("沙漠", "绿洲"), ("沙漠", "绿洲"), "沙漠"),
    (("下水道",), ("下水道",), "下水道"),
    (("秘密森林",), ("秘密森林",), "秘密森林"),
    (("姜岛",), ("姜岛",), "姜岛"),
    (("夜市",), ("夜市",), "夜市"),
)


@dataclass
class AskPlan:
    question: str
    seasons: list[str] = field(default_factory=list)
    places: list[str] = field(default_factory=list)
    place_marks: list[tuple[str, ...]] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)
    compare: str | None = None
    metric: str | None = None
    named_titles: list[str] = field(default_factory=list)
    subject_titles: list[str] = field(default_factory=list)
    intent: str = "what"


def _first_gold(text: str) -> int | None:
    raw = (text or "").strip()
    if not raw or raw == "不出售":
        return None
    if "~" in raw or "～" in raw:
        return None
    match = re.search(r"(\d[\d,]*)", raw.replace(",", ""))
    if not match:
        return None
    value = int(match.group(1).replace(",", ""))
    return value if value > 0 else None


def _asked_seasons(question: str) -> list[str]:
    found: list[str] = []
    for name, mark in (("春季", "春"), ("夏季", "夏"), ("秋季", "秋"), ("冬季", "冬")):
        if mark in question and name not in found:
            found.append(name)
    return found


def _asked_places(question: str) -> tuple[list[str], list[tuple[str, ...]]]:
    labels: list[str] = []
    marks: list[tuple[str, ...]] = []
    for triggers, place_marks, label in _PLACE_FILTERS:
        if any(trigger in question for trigger in triggers) and label not in labels:
            labels.append(label)
            marks.append(place_marks)
    return labels, marks


def _asked_kinds(question: str) -> list[str]:
    kinds: list[str] = []
    if "种子" in question or "球茎" in question:
        kinds.append("种子")
    if any(word in question for word in ("作物", "农作物")) and "种子" not in question:
        kinds.append("作物")
    if re.search(r"(?<!钓)鱼(?![竿饵店缸])", question):
        kinds.append("鱼")
    if "树苗" in question:
        kinds.append("树苗")
    return kinds


def _compare_and_metric(question: str, kinds: list[str]) -> tuple[str | None, str | None]:
    compare = None
    if any(word in question for word in ("最贵", "最高价", "最值钱", "卖得最贵")):
        compare = "max"
    elif any(word in question for word in ("最便宜", "最低价", "最便宜的")):
        compare = "min"
    metric = None
    priced = bool(compare) or any(word in question for word in _PRICE_WORDS)
    if priced and any(word in question for word in _SELL_WORDS):
        metric = "sell_price"
    elif any(word in question for word in ("购买", "买价", "杂货店")):
        metric = "buy_price"
    elif compare and "种子" in kinds:
        metric = "buy_price"
    elif compare:
        metric = "sell_price"
    elif priced:
        metric = "buy_price"
    return compare, metric


def _intent(question: str, compare: str | None, metric: str | None) -> str:
    if compare:
        return "compare"
    if metric or any(word in question for word in ("多少钱", "价格", "售价", "多贵")):
        return "price"
    if any(word in question for word in ("哪个季节", "什么季节", "哪些季节", "什么时候种")):
        return "season"
    if any(word in question for word in ("哪里", "在哪", "哪儿", "什么地方")):
        return "where"
    if any(word in question for word in ("哪些", "有哪些", "都有什么")):
        return "list"
    return "what"


def understand_question(question: str) -> AskPlan:
    text = (question or "").strip()
    kinds = _asked_kinds(text)
    compare, metric = _compare_and_metric(text, kinds)
    named = []
    for page in pages_mentioned_in(text):
        title = page.get("display_title") or page.get("title") or ""
        if title and title not in named:
            named.append(title)
    seasons = _asked_seasons(text)
    places, place_marks = _asked_places(text)
    constraint_titles = set(_SEASON_PAGES) | _KIND_HUBS
    leftover_focus = bool(kinds or compare or places)
    if leftover_focus:
        subjects = [
            title
            for title in named
            if title not in constraint_titles and title not in seasons
        ]
    else:
        subjects = list(named)
    return AskPlan(
        question=text,
        seasons=seasons,
        places=places,
        place_marks=place_marks,
        kinds=kinds,
        compare=compare,
        metric=metric,
        named_titles=named,
        subject_titles=subjects,
        intent=_intent(text, compare, metric),
    )


def _load_pages() -> list[dict]:
    conn = connect()
    pages = [
        dict(row)
        for row in conn.execute(
            """
            SELECT pageid, title,
                   COALESCE(NULLIF(display_title, ''), title) AS display_title,
                   url
            FROM wiki_pages
            """
        )
    ]
    fact_rows = conn.execute("SELECT pageid, field, value FROM wiki_facts").fetchall()
    conn.close()
    by_id: dict[int, dict[str, str]] = {}
    for row in fact_rows:
        by_id.setdefault(int(row["pageid"]), {})[row["field"]] = row["value"]
    loaded = []
    for page in pages:
        page["facts"] = by_id.get(int(page["pageid"]), {})
        loaded.append(page)
    return loaded


def _title(page: dict) -> str:
    return page.get("display_title") or page.get("title") or ""


def _season_text(facts: dict[str, str]) -> str:
    return facts.get("season") or facts.get("季节") or ""


def _place_text(facts: dict[str, str]) -> str:
    return facts.get("lives_in") or facts.get("位置") or facts.get("地点") or ""


def _matches_season(facts: dict[str, str], seasons: list[str]) -> bool:
    if not seasons:
        return True
    text = _season_text(facts)
    if not text:
        return False
    if any(season in text for season in seasons):
        return True
    # 「夏季（农场）任意季节（姜岛）」只在姜岛四季可种，不能算进春季名单。
    if any(name in text for name in _SEASON_PAGES):
        return False
    return any(mark in text for mark in ("任意", "所有"))


def _matches_place(facts: dict[str, str], place_marks: list[tuple[str, ...]]) -> bool:
    if not place_marks:
        return True
    text = _place_text(facts)
    if not text:
        return False
    return any(any(mark in text for mark in marks) for marks in place_marks)


def _is_seed(page: dict) -> bool:
    title = _title(page)
    if title.endswith("树苗") or title == "种子生产器":
        return False
    return title.endswith("种子") or title.endswith("球茎") or title in _SEED_EXTRAS


def _is_crop(page: dict) -> bool:
    title = _title(page)
    facts = page.get("facts") or {}
    if _is_seed(page) or title.endswith("树苗"):
        return False
    has_seed = bool(facts.get("seed") or facts.get("种子"))
    has_sell = bool(facts.get("sell_price") or facts.get("售出价格"))
    has_season = bool(_season_text(facts))
    return has_seed and has_sell and has_season


def _is_fish(page: dict) -> bool:
    facts = page.get("facts") or {}
    return bool(
        (facts.get("难度") or facts.get("钓鱼经验值"))
        and (facts.get("lives_in") or facts.get("位置"))
        and (facts.get("sell_price") or facts.get("售出价格"))
    )


def _is_sapling(page: dict) -> bool:
    return _title(page).endswith("树苗")


def _kind_pages(pages: list[dict], kind: str) -> list[dict]:
    check = {
        "种子": _is_seed,
        "作物": _is_crop,
        "鱼": _is_fish,
        "树苗": _is_sapling,
    }.get(kind)
    if not check:
        return []
    return [page for page in pages if check(page)]


def _other_gold(text: str) -> int | None:
    raw = text or ""
    if any(mark in raw for mark in ("煤炭", "核桃", "齐先生", "宝石")):
        return None
    if "金" not in raw and re.search(r"[（(]\d+[）)]", raw) and "：" not in raw and ":" not in raw:
        return None
    return _first_gold(raw)


def _buy_price(facts: dict[str, str]) -> tuple[int, str] | None:
    for field_name in _BUY_FIELDS:
        price = _first_gold(facts.get(field_name) or "")
        if price:
            return price, field_name
    other = _other_gold(facts.get("其他") or "")
    if other:
        return other, "其他"
    return None


def _sell_price(facts: dict[str, str]) -> tuple[int, str] | None:
    price = _first_gold(facts.get("sell_price") or "")
    if price:
        return price, "售价"
    price = _first_gold(facts.get("售出价格") or "")
    if price:
        return price, "售价"
    return None


def _shop_label(field_name: str, raw: str) -> str:
    if field_name == "其他" and raw:
        head = re.split(r"[：:]", raw, maxsplit=1)[0].strip()
        return head or "其他商店"
    if field_name == "售价":
        return "售价"
    return field_name


def _sources(pages: list[dict]) -> list[dict]:
    found = []
    seen: set[int] = set()
    for page in pages:
        pageid = int(page["pageid"])
        if pageid in seen:
            continue
        seen.add(pageid)
        found.append(
            {
                "title": _title(page),
                "url": page.get("url") or "",
                "pageid": pageid,
            }
        )
        if len(found) >= 6:
            break
    return found


_GIFT_LABELS = (
    ("loved_gifts", "最爱"),
    ("liked_gifts", "喜欢"),
    ("neutral_gifts", "一般"),
    ("disliked_gifts", "不喜欢"),
    ("hated_gifts", "讨厌"),
)
_SELL_LABELS = {
    "sell_price": "售出价（普通）",
    "sell_price_silver": "售出价（银星）",
    "sell_price_gold": "售出价（金星）",
    "sell_price_iridium": "售出价（铱星）",
}
_NOTE_FACT_SKIP = {"经验值"}


def _load_gift_items() -> dict[int, dict[str, list[str]]]:
    conn = connect()
    rows = conn.execute(
        "SELECT pageid, field, item FROM wiki_fact_items ORDER BY pageid, field, sort"
    ).fetchall()
    conn.close()
    items: dict[int, dict[str, list[str]]] = {}
    for row in rows:
        items.setdefault(int(row["pageid"]), {}).setdefault(row["field"], []).append(row["item"])
    return items


def _load_sections(pageid: int) -> list[tuple[str, str]]:
    conn = connect()
    rows = conn.execute(
        """
        SELECT heading, text FROM wiki_sections
        WHERE pageid=? AND use_for_qa=1
        ORDER BY sort
        """,
        (pageid,),
    ).fetchall()
    conn.close()
    return [(row["heading"], row["text"] or "") for row in rows]


def _gold(value: str) -> str:
    text = (value or "").strip()
    return f"{text}金" if re.search(r"\d$", text) else text


def _shop_goods() -> dict[str, list[tuple[str, str]]]:
    """各商店货物表里的购买价：物品名 -> [(商店, 价格)]。"""
    conn = connect()
    marks = ",".join("?" * len(_SHOP_PAGES))
    rows = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(display_title, ''), title) AS shop, html FROM wiki_pages
        WHERE COALESCE(NULLIF(display_title, ''), title) IN ({marks})
        """,
        _SHOP_PAGES,
    ).fetchall()
    conn.close()
    goods: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        for heading, _attrs, inner in _headed_tables(row["html"] or ""):
            headers, records = _table_records(inner)
            header = next((name for name in _SHOP_PRICE_HEADERS if name in headers), None)
            if not header:
                continue
            for record in records:
                name = (record.get("名称") or "").strip()
                price = (record.get(header) or "").strip()
                if len(name) < 2 or not re.match(r"\d", price):
                    continue
                if heading == "房屋升级":
                    name = f"农舍{name}"
                price = re.sub(r"^([\d,]+)", r"\1金", price)
                offer = (row["shop"], price)
                if offer not in goods.setdefault(name, []):
                    goods[name].append(offer)
    return goods


def _buy_offers(facts: dict[str, str]) -> list[str]:
    offers = []
    for field_name in (*_BUY_FIELDS, "其他", "建造成本"):
        value = facts.get(field_name) or ""
        if not re.search(r"\d", value):
            continue
        label = "建造费用" if field_name == "建造成本" else field_name
        if field_name == "其他":
            label = _shop_label(field_name, value)
            value = re.split(r"[：:]", value, maxsplit=1)[-1]
        offers.append(f"{label} {_gold(value)}")
    if offers and facts.get("建筑材料"):
        offers.append(f"建筑材料 {facts['建筑材料']}")
    return offers


def _price_block(name: str, side: str, prices: list[str], extra: str = "") -> str:
    return f"【{name}】本题用{side}，金额单位一律写「金」。{extra}\n{side}：{'；'.join(prices)}"


def _price_note(page: dict, metric: str | None, goods: dict[str, list[tuple[str, str]]]) -> str | None:
    """价格题只交出该用的那一种价格。两种都没有时返回 None，仍用整页要点。"""
    facts = page.get("facts") or {}
    sells = [f"{label[4:-1]} {facts[key]}金" for key, label in _SELL_LABELS.items() if facts.get(key)]
    if not sells and _sell_price(facts):
        sells = [f"普通 {_sell_price(facts)[0]}金"]
    if metric == "sell_price":
        return _price_block(_title(page), "售出价", sells, "没写品质时用普通价。") if sells else None
    buys = _buy_offers(facts) or [f"{shop} {price}" for shop, price in goods.get(_title(page), [])]
    if buys:
        return _price_block(_title(page), "购买价", buys, _FIRST_SHOP if len(buys) > 1 else "")
    if sells:
        return _price_block(_title(page), "售出价", sells, "资料里没有购买价，回答时说明这是售出价。")
    return None


def _goods_block(name: str, goods: dict[str, list[tuple[str, str]]]) -> str:
    offers = [f"{shop} {price}" for shop, price in goods[name]]
    return _price_block(name, "购买价", offers, _FIRST_SHOP if len(offers) > 1 else "")


def _goods_in_question(question: str, goods: dict, skip: list[str]) -> list[str]:
    """问句里直接写到的商店货物。长名优先，已经由页面答过的不重复。"""
    text = question
    for name in sorted(skip, key=len, reverse=True):
        text = text.replace(name, "\n")
    found = []
    for name in sorted(goods, key=len, reverse=True):
        if name in text:
            found.append(name)
            text = text.replace(name, "\n")
    return found


def _price_bits(facts: dict[str, str], metric: str | None = None) -> list[str]:
    bits: list[str] = []
    bought = _buy_price(facts) if metric != "sell_price" else None
    if bought:
        shop = _shop_label(bought[1], facts.get(bought[1]) or "")
        bits.append(f"购买单价 {shop} {bought[0]}金")
    sold = _sell_price(facts) if metric != "buy_price" else None
    if sold:
        bits.append(f"售出单价 {sold[0]}金")
    return bits


def _row_note(page: dict, metric: str | None = None) -> str:
    facts = page.get("facts") or {}
    bits = [_title(page)]
    season = _season_text(facts)
    if season:
        bits.append(f"季节 {season}")
    place = _place_text(facts)
    if place:
        bits.append(f"位置 {place}")
    bits.extend(_price_bits(facts, metric))
    return "；".join(bits)


def _page_note(page: dict, gifts: dict[int, dict[str, list[str]]]) -> str:
    facts = page.get("facts") or {}
    lines = [f"【{_title(page)}】"]
    for field_name, value in facts.items():
        if field_name in _NOTE_FACT_SKIP or not value:
            continue
        if field_name in _SELL_LABELS:
            field_name, value = _SELL_LABELS[field_name], _gold(value)
        lines.append(f"{field_name}：{value}")
    page_gifts = gifts.get(int(page["pageid"]), {})
    for field_name, label in _GIFT_LABELS:
        names = page_gifts.get(field_name) or []
        if names:
            lines.append(f"{label}：{'、'.join(names)}")
    for heading, text in _load_sections(int(page["pageid"]))[:4]:
        compact = re.sub(r"\s+", " ", text).strip()
        if compact:
            lines.append(f"{heading}：{compact[:280]}")
    return "\n".join(lines)


def _asked_gift_tiers(question: str) -> list[str]:
    if not re.search(r"礼|送|什么|哪些", question):
        return []
    text = question
    tiers = []
    for words, field_name in (
        (("不喜欢",), "disliked_gifts"),
        (("最爱", "最喜欢"), "loved_gifts"),
        (("讨厌",), "hated_gifts"),
        (("喜欢",), "liked_gifts"),
    ):
        if any(word in text for word in words):
            tiers.append(field_name)
            for word in words:
                text = text.replace(word, "")
    return tiers


def _universal_hated(pages: list[dict], villager: str, others: set[str]) -> tuple[list[str], dict | None]:
    """「友谊」页的普遍讨厌名单，去掉这位村民的个人例外。"""
    page = _find_page(pages, "友谊")
    text = dict(_load_sections(int(page["pageid"]))).get("讨厌的礼物", "") if page else ""
    listed, _mark, exceptions = text.partition("例外")
    own = " ".join(line for line in exceptions.splitlines() if line.strip().startswith(villager))
    names = [line.strip() for line in listed.splitlines()]
    names = [
        name
        for name in names
        if name and not name.endswith("。") and name not in own and name not in others
    ]
    return names, page


def _gift_note(
    page: dict, tiers: list[str], gifts: dict[int, dict[str, list[str]]], pages: list[dict]
) -> tuple[str, list[dict]]:
    title = _title(page)
    own = gifts.get(int(page["pageid"]), {})
    sections = dict(_load_sections(int(page["pageid"])))
    labels = dict(_GIFT_LABELS)
    used = [page]
    lines = [f"【{title}】本题只问{'、'.join(labels[tier] for tier in tiers)}的礼物，按名单列全。"]
    for tier in tiers:
        label = labels[tier]
        names = list(own.get(tier) or [])
        for line in sections.get(label, "").splitlines():
            line = line.strip()
            if line.startswith("所有") and "普遍" not in line and line not in names:
                names.append(line)
        if tier == "hated_gifts":
            others = {name for key, items in own.items() if key != tier for name in items}
            common, source = _universal_hated(pages, title, others)
            if common:
                names.extend(name for name in common if name not in names)
                used.append(source)
        lines.append(f"{label}：{'、'.join(names) or '无'}")
    return "\n".join(lines), used


def _find_page(pages: list[dict], title: str) -> dict | None:
    for page in pages:
        if _title(page) == title or page.get("title") == title:
            return page
    return None


def _collect_notes(question: str) -> dict | None:
    plan = understand_question(question)
    pages = _load_pages()
    gifts = _load_gift_items()
    blocks: list[str] = []
    used: list[dict] = []

    goods = _shop_goods() if plan.metric == "buy_price" and not plan.compare else {}
    tiers = _asked_gift_tiers(question)
    # 「大鸡舍」不能套用「鸡舍」页的价格，问句写的是更长的货物名时以货物表为准。
    longer = [name for name in _goods_in_question(question, goods, []) if name not in plan.subject_titles]
    named_item = bool(plan.subject_titles) and not plan.compare and plan.intent != "list"
    priced_titles: list[str] = []
    others: list[dict] = []
    if named_item:
        for title in plan.subject_titles:
            page = _find_page(pages, title)
            if not page or any(title in name for name in longer):
                continue
            priced = _price_note(page, plan.metric, goods) if plan.metric else None
            if priced:
                blocks.append(priced)
                priced_titles.append(title)
            elif tiers and gifts.get(int(page["pageid"])):
                note, sources = _gift_note(page, tiers, gifts, pages)
                blocks.append(note)
                used.extend(sources)
                continue
            else:
                others.append(page)
                continue
            used.append(page)
        # 商店货物表里直接写了价格的，不再附上没有价格的整页资料。
        for name in _goods_in_question(question, goods, priced_titles):
            blocks.append(_goods_block(name, goods))
            used.extend(filter(None, (_find_page(pages, shop) for shop, _price in goods[name])))
        if not blocks:
            for page in others:
                blocks.append(_page_note(page, gifts))
                used.append(page)
    elif goods and not plan.kinds and _goods_in_question(question, goods, []):
        for name in _goods_in_question(question, goods, []):
            blocks.append(_goods_block(name, goods))
            used.extend(filter(None, (_find_page(pages, shop) for shop, _price in goods[name])))
    elif plan.kinds:
        groups = plan.seasons or [""]
        for season in groups:
            matched: list[dict] = []
            for page in _kind_pages(pages, plan.kinds[0]):
                facts = page.get("facts") or {}
                if season and not _matches_season(facts, [season]):
                    continue
                if not _matches_place(facts, plan.place_marks):
                    continue
                matched.append(page)
            matched.sort(
                key=lambda page: (_buy_price(page.get("facts") or {}) or (0, ""))[0],
                reverse=True,
            )
            rows = [_row_note(page, plan.metric) for page in matched]
            used.extend(matched)
            if rows:
                label = f"{season}{plan.kinds[0]}" if season else plan.kinds[0]
                header = f"【{label}】"
                if plan.metric:
                    side = "售出单价" if plan.metric == "sell_price" else "购买单价"
                    header += f"本题用{side}，金额单位一律写「金」。"
                blocks.append(header + "\n" + "\n".join(rows))
    else:
        for title in plan.subject_titles or plan.named_titles:
            page = _find_page(pages, title)
            if not page:
                continue
            blocks.append(_page_note(page, gifts))
            used.append(page)

    if not blocks:
        pool = pages_mentioned_in(question) or search_wiki(question, limit=4)
        for page in pool[:4]:
            full = _find_page(pages, page.get("display_title") or page.get("title") or "")
            if not full:
                continue
            blocks.append(_page_note(full, gifts))
            used.append(full)

    if not blocks:
        return None
    return {"notes": "\n\n".join(blocks), "sources": _sources(used)}


def notes_for_model(question: str, history: list | None = None) -> dict | None:
    """只检索当前这句的资料，不写出答案，也不沿用上一问。"""
    return _collect_notes(question)
