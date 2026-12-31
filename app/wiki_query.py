"""按问句检索结构化 Wiki 资料，只交出要点，不直接写答案。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from . import chat_model
from .db import connect
from .wiki import _headed_tables, _table_records, content_terms, expand_question_aliases, pages_mentioned_in
from .wiki_structure import LEAD_HEADING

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
_OPEN_WORDS = ("开门", "关门", "开店", "营业", "打烊", "开放时间")
_COUNT_WORDS = re.compile(r"多少(?!钱|金|天)|几种|几个")
_PROFIT_WORDS = re.compile(r"赚钱|挣钱|划算|收益|利润|赚得|赚的")
_NOT_PLANTING = re.compile(r"养|动物|酿|加工|钓|鱼|矿")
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
    if re.search(r"作物|种(?:什么|啥|哪些)", question) and "种子" not in question:
        kinds.append("作物")
    if re.search(r"(?<![钓人])鱼(?![竿饵店缸塘籽])", question):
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
    if (_is_seed(page) and title != "咖啡豆") or title.endswith("树苗"):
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
                if not name or not re.match(r"\d", price):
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
    in_shops = [f"{shop} {price}" for shop, price in goods.get(_title(page), [])]
    buys = _buy_offers(facts)
    # 动物页只写「购买价格 800」，没写在哪买，货物表里有店名。
    if in_shops and (not buys or all(offer.startswith("购买价格") for offer in buys)):
        buys = in_shops
    if buys:
        return _price_block(_title(page), "购买价", buys, _FIRST_SHOP if len(buys) > 1 else "")
    if sells:
        return _price_block(_title(page), "售出价", sells, "资料里没有购买价，回答时说明这是售出价。")
    return None


def _tidy(text: str) -> str:
    """「木材 （300） 石头 （100）」写成「木材（300）、石头（100）」。"""
    text = re.sub(r"\s+（", "（", text)
    text = re.sub(r"）[ \t]+(?=\S)", "）、", text)
    return re.sub(r"(金)[ \t]+(?=[^\s（；])", r"\1，", text)


def _price_answer(note: str) -> str:
    """价格要点只有一行价格，不用 AI 也能直接回答。"""
    head, _mark, line = note.partition("\n")
    name = re.match(r"【(.+?)】", head)[1]
    side, _mark, prices = line.partition("：")
    if "完成" in prices or not re.search(r"\d", prices):
        return ""
    prices = re.sub(r"(?<=\d) （", "金（", prices.replace("购买价格 ", ""))
    lead = "Wiki 没写在哪里能买到它，下面是卖出去的价格。\n" if "没有购买价" in head else ""
    return f"{lead}{name}的{side}：{_tidy(prices)}。"


def _goods_block(name: str, goods: dict[str, list[tuple[str, str]]]) -> str:
    offers = [f"{shop} {price}" for shop, price in goods[name]]
    return _price_block(name, "购买价", offers, _FIRST_SHOP if len(offers) > 1 else "")


def _upgrade_note(question: str, pages: list[dict]) -> tuple[str, dict, str] | None:
    """鸡舍、畜棚升级的价格写在商店货物表里，名字是「大鸡舍」「高级鸡舍」，不能套用「鸡舍」的价格。"""
    asked = re.search(r"鸡舍|畜棚", question)
    page = _find_page(pages, "木匠的商店")
    if not asked or "升级" not in question or not page:
        return None
    goods = _shop_goods()
    steps = [(name, goods[name][0][1]) for name in (f"大{asked.group(0)}", f"高级{asked.group(0)}") if goods.get(name)]
    if not steps:
        return None
    intro = "在木匠的商店找罗宾升级，要按顺序升，每次两天。每次的花费和材料："
    lines = [f"第{number}次升级成{name}：{price}" for number, (name, price) in zip("一二", steps)]
    simple = _only_asks(question, f"(?:升级{asked[0]}|{asked[0]}升级)", _PRICE_TAIL + "|(?:需要|要)?什么(?:材料)?")
    answer = _tidy("\n".join([intro, *lines])) if simple else ""
    return "\n".join([f"【{asked.group(0)}升级】{intro}", *lines]), page, answer


def _goods_in_question(question: str, goods: dict, skip: list[str]) -> list[str]:
    """问句里直接写到的商店货物。长名优先，已经由页面答过的不重复。"""
    text = question
    for name in sorted(skip, key=len, reverse=True):
        text = text.replace(name, "\n")
    found = []
    for name in sorted(goods, key=len, reverse=True):
        if len(name) > 1 and name in text:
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


def _room() -> int:
    """一次交给模型的资料大约多少字。云端按字数收费，4000 字已经够答；本机小模型读不了太多。"""
    return 4000 if chat_model.provider() == "cloud" else 3000


# 问法和 Wiki 用词不同，补上 Wiki 会写的词，帮着找到对的段落。
_CUES = tuple(
    (re.compile(asked), words.split())
    for asked, words in (
        (r"获得|得到|弄到|哪.{0,2}买|怎么买|怎么拿|入手", "获得 获取 来源 购买 出售 奖励 掉落"),
        (r"多少钱|价格|费用|花多少", "花费 购买 价格 费用"),
        (r"几点|开门|关门|营业|星期几|周几", "营业 营业时间 上午"),
        (r"解锁|怎么进|怎么去|怎么开|修好|修复", "解锁 需要 前往 进入 修复 完成"),
        (r"怎么做|怎么造|怎么制|材料|升级|配方", "配方 材料 打造 升级 建造"),
        (r"体力|回血|能量", "能量 生命值"),
        (r"捡|采", "采集"),
        (r"翻", "翻动 翻找"),
        (r"赚钱|挣钱|划算", "利润 收益 赚钱 售价"),
        (r"能种|种什么|种哪些", "农作物 种植"),
        (r"一共|总共|所有|全部", "所有 全部 总共 一共"),
        (r"几级|等级|\d+\s*级", "等级"),
    )
)
# 几乎每页都有的动作词，只当线索，不能靠它们定页面。
_ACTION_WORDS = frozenset("获得 获取 得到 购买 出售 制作 使用 完成 开始 进入 前往 解锁 升级 建造 位置 时间".split())
_WEAK_WORDS = frozenset(
    "什么 怎么 怎样 如何 多少 哪些 哪里 哪个 哪儿 几个 可以 需要 一个 一共 最多 为什么 是不是 有没有 "
    "时候 请问 知道 告诉 星露谷 物语 游戏 这个 那个 比较 应该 能够 一下 就是".split()
)
_SEASON_WORDS = frozenset(f"{mark}{tail}" for mark in "春夏秋冬" for tail in "季天")
_TALK_HEADING = re.compile(r"对话|台词|语录|事件")


def _search_words(question: str) -> dict[str, float]:
    """问句里用来找段落的词和分量。"""
    import logging

    import jieba

    jieba.setLogLevel(logging.ERROR)
    text = re.sub(r"([春夏秋冬])天", r"\1季", expand_question_aliases(question))
    words: dict[str, float] = {}
    for word in [*content_terms(text), *jieba.lcut(text), *content_terms(question)]:
        word = word.strip().lstrip("那这")
        if len(word) >= 2 and word not in _WEAK_WORDS and re.search(r"[\u4e00-\u9fffA-Za-z]", word):
            words[word] = 0.15 if word in _ACTION_WORDS else 1.0
    for asked, extra in _CUES:
        if asked.search(question):
            for word in extra:
                words.setdefault(word, 0.15)
    return words


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'data-sort-value="[^"]*"', "", text or "")).strip()


def _cut(text: str, size: int = 450) -> list[str]:
    """长小节切成几段，尽量在空格或句号后面断开。"""
    parts = []
    while len(text) > size:
        at = max(text.rfind(mark, size // 2, size) for mark in (" ", "。")) + 1 or size
        parts.append(text[:at].strip())
        text = text[at:]
    return [*parts, text.strip()] if text.strip() else parts


def _rank(texts: list[tuple[str, str]], words: dict[str, float]) -> list[float]:
    """每段（标题，正文）和问句的相关程度：少见的词分量大，写在标题里的更算数。"""
    counts = [
        {word: body.count(word) + 3 * head.count(word) for word in words if word in body or word in head}
        for head, body in texts
    ]
    seen = {word: sum(1 for found in counts if word in found) for word in words}
    average = sum(len(body) for _head, body in texts) / max(len(texts), 1) or 1
    scores = []
    for (head, body), found in zip(texts, counts):
        length = 0.4 + 0.6 * len(body) / average
        score = sum(
            words[word] * math.log(1 + len(texts) / seen[word]) * times * 2.2 / (times + 1.2 * length)
            for word, times in found.items()
        )
        scores.append(score * (0.2 if _TALK_HEADING.search(head) else 1))
    return scores


def _section_lines(sections: list[tuple[str, str]], words: dict[str, float], room: int) -> list[str]:
    """放得下就给整页，放不下就留开头和最相关的几段，仍按原来的顺序。"""
    parts = [(heading, _compact(text)) for heading, text in sections]
    parts = [(heading, text) for heading, text in parts if text]
    if sum(len(text) for _heading, text in parts) > room:
        parts = [(heading, piece) for heading, text in parts for piece in _cut(text)]
        scores = _rank(parts, words)
        order = sorted(range(len(parts)), key=lambda index: (parts[index][0] != LEAD_HEADING, -scores[index]))
        kept = set()
        for index in order:
            if len(parts[index][1]) > room:
                continue
            room -= len(parts[index][1])
            kept.add(index)
        parts = [part for index, part in enumerate(parts) if index in kept]
    lines: list[str] = []
    last = None
    for heading, text in parts:
        if heading == last:
            lines[-1] += f" {text}"
        else:
            lines.append(f"{heading}：{text}")
        last = heading
    return lines


def _passages(question: str, skip: set[int], room: int) -> tuple[list[str], list[int]]:
    """在全部 Wiki 小节里找最相关的几段。答案常写在别的页面中间，光看页面名找不到。"""
    words = _search_words(question)
    # 「那夏天呢」只剩季节，不知道问的是什么，不能随便找几段来答。
    if all(weight < 1 or word in _SEASON_WORDS for word, weight in words.items()):
        return [], []
    conn = connect()
    rows = conn.execute(
        """
        SELECT s.pageid, COALESCE(NULLIF(p.display_title, ''), p.title) AS title, s.heading, s.text
        FROM wiki_sections s JOIN wiki_pages p USING (pageid)
        WHERE s.use_for_qa=1 AND s.text != ''
        """
    ).fetchall()
    conn.close()
    rows = [row for row in rows if int(row["pageid"]) not in skip]
    # 问的主要是 Wiki 里从没出现过的东西，靠剩下的零碎词找到的段落答非所问。
    strong = [word for word, weight in words.items() if weight >= 1]
    known = [word for word in strong if any(word in row["text"] or word in row["title"] for row in rows)]
    # 「离婚要」是切词切歪的，里面有认得的「离婚」，不算陌生词。
    strange = [word for word in strong if word not in known and not any(part in word for part in known)]
    strange = [word for word in strange if not any(word != other and word in other for other in strange)]
    if sum(map(len, known)) * 2 < sum(map(len, strange)) or not known:
        return [], []
    scores = _rank([(f"{row['title']} {row['heading']}", row["text"]) for row in rows], words)
    best = sorted(range(len(rows)), key=lambda index: -scores[index])[:6]
    blocks: list[str] = []
    pageids: list[int] = []
    for index in best:
        row = rows[index]
        if room < 200 or scores[index] < 0.45 * scores[best[0]] or not scores[index]:
            break
        line = " ".join(_section_lines([(row["heading"], row["text"])], words, min(room, 1500)))
        if not line:
            continue
        blocks.append(f"【{row['title']}】\n{line}")
        room -= len(line)
        pageids.append(int(row["pageid"]))
    return blocks, pageids


def _page_note(page: dict, gifts: dict[int, dict[str, list[str]]], question: str, room: int) -> str:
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
    room -= sum(len(line) for line in lines)
    sections = _load_sections(int(page["pageid"]))
    # 上面已经按档次列过礼物，不再重复「送礼」一节。
    if page_gifts:
        sections = [(heading, text) for heading, text in sections if heading not in {"送礼", *dict(_GIFT_LABELS).values()}]
    for line in _section_lines(sections, _search_words(question), room):
        if line.startswith(f"{LEAD_HEADING}："):
            lines.insert(1, line)
        else:
            lines.append(line)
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


_ALSO = "名单以外，"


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
        common = next((line.strip() for line in sections.get(label, "").splitlines() if "所有普遍" in line), "")
        friendship = _find_page(pages, "友谊")
        if tier == "liked_gifts" and common and friendship:
            shared = dict(_load_sections(int(friendship["pageid"]))).get("喜欢的礼物", "")
            kinds = [line.strip() for line in shared.partition("例外")[0].splitlines()[1:] if line.strip()]
            lines.append(f"{_ALSO}{title}也喜欢{common}。普遍喜欢的礼物有：{'；'.join(kinds)}。")
            used.append(friendship)
    return "\n".join(lines), used


def _gift_answer(note: str, title: str) -> str:
    lines = []
    for line in note.splitlines()[1:]:
        if not line.startswith(_ALSO):
            lines.append(f"{title}{line.replace('：', '的礼物：', 1)}。".replace("所有 ", "所有"))
            continue
        common, _mark, listed = line.partition("。普遍喜欢的礼物有：")
        # 「所有的花（其中虞美人花是讨厌的）」只留「花」；这个人不喜欢的那几类不写。
        kinds = [re.sub(r"（.*?）|^所有的|^全部|包括蕨菜", "", kind) for kind in listed.rstrip("。").split("；")]
        kinds = [kind for kind in kinds if kind not in common]
        lines.append(f"{common}，有{'、'.join(kinds)}。里面有个别例外，见 Wiki 的「友谊」页。")
    return "\n".join(lines)


def _own_shops(pages: list[dict], person: dict) -> list[dict]:
    """问某人几点开门，问的是他的店。店铺页的「居民」里写着他。"""
    if (person.get("facts") or {}).get("开放时间"):
        return []
    found = []
    for page in pages:
        facts = page.get("facts") or {}
        if facts.get("开放时间") and _title(person) in (facts.get("居民") or "").split():
            found.append(page)
    return found


def _hours_note(shop: dict, person: str) -> str:
    facts = shop["facts"]
    lines = [f"【{_title(shop)}】{person}在这里，本题问的是这里的开放时间。"]
    lines += [f"{name}：{facts[name]}" for name in ("开放时间", "非营业时间") if facts.get(name)]
    return "\n".join(lines)


def _hours_answer(shop: dict, person: str) -> str:
    facts = {}
    for name in ("开放时间", "非营业时间"):
        text = re.sub(r"\s+(?=：)", "", (shop["facts"].get(name) or "").strip())
        text = re.sub(r"(?<=\d)\s+(?=[\u4e00-\u9fff]+：)", "；", text)
        facts[name] = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff（(])", "", text)
    where = _title(shop)
    lines = [f"{person}在{where}，开放时间：{facts['开放时间']}。" if person != where else f"{where}的开放时间：{facts['开放时间']}。"]
    if facts["非营业时间"] not in ("", "无", "从不关闭"):
        lines.append(f"不营业的时间：{facts['非营业时间']}。")
    return "\n".join(lines)


def _hub_groups(category: str) -> dict[str, list[str]]:
    """「农作物」「鱼」这类总表页的分类，和每一类列出的名称。"""
    conn = connect()
    rows = conn.execute(
        "SELECT name, subcategory FROM wiki_entities WHERE category=? ORDER BY id", (category,)
    ).fetchall()
    conn.close()
    groups: dict[str, list[str]] = {}
    for row in rows:
        names = groups.setdefault(row["subcategory"] or "其他", [])
        # 「鱼」页的表格里混进了「水手职业」，那是职业。
        if row["name"] not in names and not row["name"].endswith("职业"):
            names.append(row["name"])
    return groups


def _count_note(kind: str, question: str) -> tuple[str, str, str]:
    """问一共有多少种时，直接给总数，不让模型自己数。返回要点、总表页名和现成的答案。"""
    if kind == "作物":
        hub, extra, groups = "农作物", "不含混合种子和野生种子", _hub_groups("Crop")
    else:
        hub, extra, groups = "鱼", "包括蟹笼抓的，不含海藻和凝胶", _hub_groups("Fish")
        groups.pop("其他", None)
    total = len({name for names in groups.values() for name in names})
    lines = [f"【{hub}】Wiki「{hub}」页一共列出 {total} 种{hub}，{extra}。"]
    lines += [f"{group}（{len(names)} 种）：{'、'.join(names)}" for group, names in groups.items()]
    words = ("农作物", "作物", "庄稼") if kind == "作物" else ("鱼", "鱼类")
    answer = _list_answer(question, hub, total, extra, groups, hub) if _asks_list(question, words) else ""
    return "\n".join(lines), hub, answer


@dataclass(frozen=True)
class _ListPage:
    """名单写在 Wiki 总表页里的一类东西。表格不在正文要点里，要单独读。"""

    words: tuple[str, ...]
    page: str
    tables: tuple[str, ...] = ("",)  # 名单所在的小节，空字符串是没有小节标题的表格
    column: str = "名称"
    by_heading: bool = False  # 没有名单表格，每个三级小节就是一种
    merge_same: bool = False  # 同名的几行算一种
    remark: str = ""


_LIST_PAGES = (
    _ListPage(("水果",), "水果"),
    _ListPage(("蔬菜",), "蔬菜"),
    _ListPage(("花", "花卉", "鲜花"), "花", remark="蒲公英和黄水仙在游戏里算采集品，不算花"),
    _ListPage(("果树",), "果树", by_heading=True),
    _ListPage(("矿物",), "矿物", ("可采集矿物", "宝石", "晶球矿物"), remark="不含没打开的晶球"),
    _ListPage(("宝石",), "矿物", ("宝石",)),
    _ListPage(("古物",), "古物", ("古物",), remark="诡异玩偶有绿色和黄色两种，分开算"),
    _ListPage(("帽子",), "帽子", ("可获得的帽子",)),
    _ListPage(("戒指",), "戒指"),
    _ListPage(("鞋", "鞋子", "靴子", "鞋类"), "鞋类"),
    _ListPage(("料理", "菜", "菜品", "菜肴", "菜谱", "食谱"), "烹饪", ("食谱",)),
    _ListPage(("鱼饵",), "鱼饵", ("鱼饵种类",)),
    _ListPage(("渔具",), "渔具", ("渔具",)),
    _ListPage(("肥料",), "肥料", ("肥料类型",), remark="包括保湿土壤和生长激素"),
    _ListPage(("书", "书籍"), "书", ("能力之书", "技能之书")),
    _ListPage(("武器",), "武器", ("剑", "匕首", "棍棒", "弹弓"), remark="不含 Wiki 标明无法获得的细剑和银河弹弓"),
    _ListPage(
        ("动物", "农场动物"),
        "动物",
        ("鸡", "鸭", "兔子", "恐龙", "奶牛", "山羊", "绵羊", "猪", "鸵鸟"),
        merge_same=True,
        remark="只算能养来产东西的农场动物，不含宠物和马，只有颜色不同的算一种",
    ),
    _ListPage(("节日",), "节日", by_heading=True),
    _ListPage(("成就",), "成就", ("成就列表",), column="成就"),
)
_UNIT = "[种个款本道位名只条把件顶双枚类]"
_LIST_LEAD = re.compile(
    r"(?:请问|星露谷物语|星露谷|游戏|里面|里|中|内|一共|总共|现在|目前|到底|全部|所有|都|共|有|是|的|能|可以|"
    r"[春夏秋冬][季天]|[\s，,])*"
)


def _bare(question: str) -> str:
    """去掉句尾的标点和语气词。"""
    return re.sub(r"(?:呢|啊|呀|吗|吧)?[\s？?。！!~～]*$", "", question.strip())


def _asks_list(question: str, names: tuple[str, ...]) -> bool:
    """整句只问「有多少种水果」「水果有哪些」才算；带别的条件时总数不对。"""
    text = _bare(question)
    words = "|".join(sorted(names, key=len, reverse=True))
    asked = re.search(
        rf"(?:(?:多少|几){_UNIT}?(?:不同)?的?|哪些|哪几{_UNIT}|什么)(?:{words})$"
        rf"|(?:{words})(?:一共|总共|都|共)*(?:有|是|包括)?(?:多少{_UNIT}?|几{_UNIT}|哪些|哪几{_UNIT}|什么)$",
        text,
    )
    return bool(asked and _LIST_LEAD.fullmatch(text[: asked.start()]))


_PRICE_TAIL = (
    r"(?:现在|一般)?(?:需要|要花|能卖|要|得|卖|值|花)?(?:多少(?:钱|金币?)|什么价格?)"
    r"|的?(?:价格|售价|价钱)(?:是?多少|是什么)?"
)
_HOURS_TAIL = (
    r"(?:一般|每天|平时|都)?是?(?:几点钟?|什么时候|星期几|周几|哪天|哪几天)不?(?:开门|关门|开店|营业|打烊|开放|休息)"
    r"|的?(?:营业|开放|开门|关门)时间(?:是什么时候|是什么|是几点|是多少)?"
)
_GIFT_TAIL = r"都?(?:最爱|最喜欢|不喜欢|喜欢|讨厌)的?(?:收到)?(?:什么|哪些)?的?(?:礼物|东西)?(?:是什么|有哪些|是哪些|有什么)?"


def _only_asks(question: str, name: str, tail: str) -> bool:
    """整句就是「某某多少钱」这种，没有别的条件，程序可以直接回答，不用 AI。name 是正则。"""
    return bool(re.fullmatch(rf"{_LIST_LEAD.pattern}(?:{name})(?:{tail})", _bare(question)))


def _list_asked(question: str) -> _ListPage | None:
    return next((item for item in _LIST_PAGES if _asks_list(question, item.words)), None)


def _list_answer(
    question: str, label: str, total: int, remark: str, groups: dict[str, list[str]], page: str, season: str = ""
) -> str:
    """数量和名单都现成，直接写成答案。"""
    first = f"{season}一共有 {total} {'个' if label == '节日' else '种'}{label}" + (f"，{remark}。" if remark else "。")
    shown = [(heading, names) for heading, names in groups.items() if names]
    if total > 40 and _COUNT_WORDS.search(question):
        if len(shown) > 1:
            first += "\n其中" + "、".join(f"{heading} {len(names)} 种" for heading, names in shown) + "。"
        else:
            first += f"\n比如{'、'.join(shown[0][1][:8])}。"
        return f"{first}\n完整名单在 Wiki 的「{page}」页。"
    if len(shown) == 1:
        return f"{first}\n分别是：{'、'.join(shown[0][1])}。"
    return "\n".join([first, *(f"{heading}（{len(names)} 种）：{'、'.join(names)}" for heading, names in shown)])


def _listed_names(item: _ListPage, page: dict, seasons: list[str]) -> dict[str, list[str]] | None:
    """各小节列出的名称。问了季节而名单没有季节一栏时返回 None。"""
    conn = connect()
    groups: dict[str, list[str]] = {}
    if item.by_heading:
        rows = conn.execute(
            "SELECT heading, level FROM wiki_sections WHERE pageid=? ORDER BY sort", (page["pageid"],)
        ).fetchall()
        conn.close()
        parent = ""
        for row in rows:
            if row["level"] == 2:
                parent = row["heading"]
            elif parent in _SEASON_PAGES and (not seasons or parent in seasons):
                groups.setdefault(parent, []).append(row["heading"])
        return groups
    html = conn.execute("SELECT html FROM wiki_pages WHERE pageid=?", (page["pageid"],)).fetchone()["html"]
    conn.close()
    for heading, attrs, inner in _headed_tables(html or ""):
        headers, records = _table_records(inner)
        if heading not in item.tables or "wikitable" not in attrs.lower() or item.column not in headers:
            continue
        if seasons and "季节" not in headers:
            return None
        names = groups.setdefault(heading, [])
        for record in records:
            # 「（2）」是一次做几个。「农耕人 (+10%)」是表头的第二行。
            name = re.sub(r"\s*（\d+）$", "", record.get(item.column, "")).strip()
            if not name or "(+10%)" in name or not _matches_season(record, seasons):
                continue
            if item.merge_same and name in names:
                continue
            names.append(name)
    return groups


def _list_note(question: str, seasons: list[str], pages: list[dict]) -> tuple[str, dict, str] | None:
    item = _list_asked(question)
    page = _find_page(pages, item.page) if item else None
    groups = _listed_names(item, page, seasons) if page else None
    total = sum(len(found) for found in (groups or {}).values())
    if not total:
        return None
    label = "、".join(seasons) + ("的" if seasons else "") + item.words[0]
    lines = [f"【{label}】Wiki「{item.page}」页一共列出 {total} 种{label}" + (f"，{item.remark}。" if item.remark else "。")]
    if _COUNT_WORDS.search(question):
        lines[0] += "回答时先写总数，" + ("名单太长，只举几个例子。" if total > 40 else "再列出全部名称。")
    for heading, found in groups.items():
        if found:
            lines.append((f"{heading}（{len(found)} 种）：" if len(groups) > 1 else "") + "、".join(found))
    return "\n".join(lines), page, _list_answer(
        question, item.words[0], total, item.remark, groups, item.page, "、".join(seasons)
    )


def _people_note(question: str, pages: list[dict]) -> tuple[str, dict, str] | None:
    """「居民」页的名单分在几个小节里，能送礼的和不能送礼的要分开数。"""
    text = re.sub(r"[\s？?。！!]+$", "", question)
    page = _find_page(pages, "居民")
    if not page or not re.fullmatch(
        _LIST_LEAD.pattern
        + rf"(?:(?:多少|几){_UNIT}?|哪些)(?:村民|居民|NPC|npc)"
        + rf"|{_LIST_LEAD.pattern}(?:村民|居民|NPC|npc)(?:一共|总共|都)*有(?:多少{_UNIT}?|几{_UNIT}|哪些)",
        text,
    ):
        return None
    sections = dict(_load_sections(int(page["pageid"])))
    groups = {}
    for heading in ("单身男性", "单身女性", "可社交人物", "其他人物"):
        names = [line.strip() for line in sections.get(heading, "").splitlines() if line.strip()]
        # 「其他人物」后面接着页尾导航，从「居民」这一行开始就不是名单了。
        groups[heading] = names[: names.index("居民")] if "居民" in names else names
    others = groups.pop("其他人物")
    total = sum(len(names) for names in groups.values())
    if not total:
        return None
    lines = [f"【居民】Wiki「居民」页列出 {total} 位能提升好感度的居民，另有 {len(others)} 位不能提升好感度的其他人物。"]
    lines += [f"{heading}（{len(names)} 位）：{'、'.join(names)}" for heading, names in groups.items()]
    lines.append(f"其他人物（{len(others)} 位）：{'、'.join(others)}")
    answer = f"能提升好感度的居民有 {total} 位，另外还有 {len(others)} 位不能提升好感度的人物。"
    return "\n".join(lines), page, "\n".join([answer, *lines[1:]])


_PER_DAY = re.compile(
    r"(?:([\u4e00-\u9fffA-Za-z]{2,10})：)?(≈?[-−]?\d+(?:\.\d+)?)/天(?:\s*([1-9])(?!\d))?\*?\s*(?:（([^）]*)）)?"
)


def _daily_profit(text: str, first_year: bool, ranking: bool = False) -> list[tuple[float, str]]:
    """作物小节里写好的每日收益，原样取出，脚注编号换成脚注内容。

    土豆有时多收一个，Wiki 写了「没有多收」和「平均」两个数。排名时只留平均数，免得新手不知道看哪个。"""
    flat = re.sub(r"\s+", " ", text)
    footnotes = dict(re.findall(r" ([1-9]) (\D+?)(?= [1-9] |$)", flat[flat.rfind("/天") :]))
    found = []
    for label, amount, mark, remark in _PER_DAY.findall(flat):
        # 草莓种子第一年只能在复活节买到，不能按春季第一日算。
        if first_year and label == "春季第一日":
            continue
        remark = remark or footnotes.get(mark, "").strip()
        if remark.startswith("没有额外的"):
            if ranking:
                continue
            remark = "每次只收1个时"
        remark = re.sub(r"^([\d.]+)个[^/]+/收获$", r"有时会多收，按平均每次收\1个算", remark)
        value = float(amount.replace("≈", "").replace("−", "-"))
        shown = f"{label} " if label else ""
        found.append((value, f"{shown}{amount}金/天" + (f"（{remark}）" if remark else "")))
    return found


def _planting_season(facts: dict[str, str]) -> str:
    # 葡萄的「夏季（夏季种子、采集）」是野外采集，不是种下去的。
    text = re.sub(r"[^\s（）]+\s*（[^）]*采集[^）]*）", "", _season_text(facts))
    return text.strip(" •、\n")


def _grows_in(facts: dict[str, str], seasons: list[str]) -> bool:
    return _matches_season({"season": _planting_season(facts)}, seasons)


def _festival_days(pages: list[dict]) -> dict[str, str]:
    """节日名 -> 日期，取自「节日」页。"""
    page = _find_page(pages, "节日")
    days = {}
    for heading, text in _load_sections(int(page["pageid"])) if page else []:
        found = re.search(r"[春夏秋冬]季\d+日(?:至\d+日)?", text)
        if found:
            days[heading] = found[0]
    return days


def _seed_wait(offers: list[str], days: dict[str, str]) -> str:
    """种子不是开局就能买到时，说明要等什么。"""
    shops = [offer.split(" ")[0] for offer in offers]
    if shops and all(shop in days for shop in shops):
        return "要等到" + "、".join(f"{days[shop]}的{shop}" for shop in shops) + "才能买种子"
    if shops == ["绿洲"]:
        return "绿洲在沙漠，要先修好巴士才能去买种子"
    return ""


def _profit_note(plan: AskPlan, pages: list[dict]) -> tuple[str, list[dict]] | None:
    """比较种什么赚钱。每日收益用「农作物」页写好的数，不另外计算。"""
    hub = _find_page(pages, "农作物")
    if not hub:
        return None
    first_year = bool(re.search(r"第一年|第1年|新手|刚开局", plan.question))
    sections = dict(_load_sections(int(hub["pageid"])))
    groups = _hub_groups("Crop")
    asked = set(plan.subject_titles)
    named = [name for names in groups.values() for name in names if asked & {name, f"{name}种子"}]
    regular: list[tuple[float, str, dict]] = []
    special: list[tuple[float, str, dict]] = []
    days = _festival_days(pages)
    waits: set[str] = set()
    for group, names in groups.items():
        for name in names:
            page = _find_page(pages, name)
            text = sections.get(name, "")
            profits = _daily_profit(text, first_year, ranking=not named)
            if not page or not profits or (named and name not in named):
                continue
            facts = page.get("facts") or {}
            if not named and plan.seasons and group[:2] not in plan.seasons and not _grows_in(facts, plan.seasons):
                continue
            second_year = "第2年开始可购买" in text
            if first_year and second_year and not named:
                continue
            seed = _find_page(pages, facts.get("seed") or "") or _find_page(pages, f"{name}种子")
            offers = _buy_offers(seed["facts"]) if seed else []
            bits = [name, f"每日收益 {'、'.join(shown for _value, shown in profits)}"]
            if not plan.seasons and _planting_season(facts):
                bits.append(f"季节 {_planting_season(facts)}")
            if offers:
                bits.append(f"种子 {'、'.join(offers)}")
            wait = _seed_wait(offers, days)
            if wait:
                bits.append(wait)
                waits.add(name)
            if second_year:
                bits.append("种子第2年才开始卖")
                waits.add(name)
            limited = re.search(r"只能在[^。\n]*种植", text)
            if limited:
                bits.append(limited.group(0))
            rows = regular if named or (offers and group != "特殊作物") else special
            rows.append((max(value for value, _shown in profits), "；".join(bits), page))
    if not regular and not special:
        return None
    lines = [
        f"【{'、'.join(plan.seasons)}作物每日收益】按普通品质算，不含肥料和职业加成。"
        + ("已去掉第一年买不到种子的作物。" if first_year and not named else "")
    ]
    for rows, label in (
        (regular, ("" if named else "种子能在商店或节日买到的，") + "从高到低排，第一行最赚钱："),
        (special, "种子不好买，或只能在特定地方种的，单独列出："),
    ):
        if rows:
            rows.sort(key=lambda row: row[0], reverse=True)
            lines += [label, *(row[1] for row in rows)]
    ready = [row for row in regular if _title(row[2]) not in waits]
    if not named and ready and ready[0] is not regular[0]:
        best, now = (
            _title(row[2]) + ("" if plan.seasons else f"（{_planting_season(row[2]['facts'])}种）") for row in (regular[0], ready[0])
        )
        lines.append(
            f"不用等的作物里，最赚钱的是{now}。"
            f"回答时第一句写最赚钱的是{best}，写明什么时候、在哪里才能买到种子；"
            f"第二句再写买到之前种{now}。两种都写上每日收益和种子价格。"
        )
    return "\n".join(lines), [hub, *(row[2] for row in regular + special)]


def _cheap_crops(note: str, pages: list[dict]) -> str:
    """手头没钱时，每季只留种子最多 60 金、马上能买到的两种。按季节分好，免得模型把季节写错。"""
    lines = ["【种子便宜的作物】杂货店就能买到，每季列出每日收益最高的两种："]
    rows = [row for row in note.splitlines() if "；种子 " in row and "才" not in row]
    for season in ("春季", "夏季", "秋季"):
        cheap = [
            row
            for row in rows
            if re.search(rf"；季节 [^；]*{season}", row)
            and (price := re.search(r"；种子 杂货店 (\d+)金", row))
            and int(price[1]) <= 60
        ]
        lines += [f"{season}：{re.sub(r'；季节 [^；]*', '', row)}" for row in cheap[:2]]
    guide = _find_page(pages, "新手指南")
    intro = dict(_load_sections(int(guide["pageid"]))).get(LEAD_HEADING, "") if guide else ""
    if intro:
        lines += ["", "【新手指南】", re.sub(r"\s+", " ", intro).strip()]
    lines.append("提问的人手头没钱：先讲不用买东西的赚钱办法，再按季节推荐上面的作物。")
    return "\n".join(lines)


def _first_money_note(pages: list[dict]) -> tuple[str, list[dict]] | None:
    """刚开局怎么弄到钱。「新手指南」整页大多在讲按键、地图和送礼，只取讲收入和第一次收获的几节。"""
    guide = _find_page(pages, "新手指南")
    if not guide:
        return None
    sections = dict(_load_sections(int(guide["pageid"])))
    lines = ["【新手指南】"]
    for heading in (LEAD_HEADING, "第一次收获", "提示"):
        if sections.get(heading):
            lines.append(f"{heading}：" + re.sub(r"\s+", " ", sections[heading]).strip())
    used = [guide]
    profit = _profit_note(understand_question("第一年春天种什么最赚钱"), pages)
    if profit:
        rows = [line for line in profit[0].splitlines() if "；种子 " in line and "才能" not in line][:3]
        names = {row.split("；")[0] for row in rows}
        lines += ["", "【春季作物每日收益】开局就能买到种子的，从高到低：", *rows]
        used += [page for page in profit[1] if _title(page) in names | {"农作物"}]
    lines.append("只讲怎么尽快弄到第一笔钱：先做什么，拿到钱再买什么种子，另外还能靠什么赚钱。")
    return "\n".join(lines), used


# 「牛奶」「鸡舍」说的不是动物。
_ANIMAL_WORDS = {
    "鸡": r"(?<!田)鸡(?![蛋舍尾油])", "鸭": r"鸭(?![蛋毛])", "兔子": r"兔(?!子的脚)", "牛": r"牛(?![奶仔])",
    "山羊": r"(?<!绵)羊(?![奶毛])", "绵羊": r"(?<!山)羊(?![奶毛])", "猪": r"猪(?!车)", "鸵鸟": r"鸵鸟(?!蛋)", "恐龙": r"恐龙(?!蛋)",
}


def _made_goods(pages: list[dict]) -> dict[str, tuple[str, str]]:
    """动物产品 -> (做成什么, 卖价)。取自「加工动物制品的收益」页，普通品质、没有职业加成的那一行。"""
    page = _find_page(pages, "加工动物制品的收益")
    text = dict(_load_sections(int(page["pageid"]))).get("详细利润", "") if page else ""
    made: dict[str, tuple[str, str]] = {}
    for block in re.split(r"\n\s*\n", text):
        cells = [cell.strip() for cell in block.splitlines() if cell.strip()]
        if len(cells) == 8 and cells[1:3] == ["普通", "—"]:
            goods = re.sub(r"（(\d+)）", lambda count: "" if count[1] == "1" else f"（共{count[1]}份）", cells[4])
            made.setdefault(cells[0], (goods, cells[6]))
    return made


def _animal_profit_note(question: str, pages: list[dict]) -> tuple[str, list[dict]] | None:
    """养什么赚钱。Wiki 没有每日收益，只把买价、多久产一次和卖价列出来，不替它排名。"""
    named = [name for name, words in _ANIMAL_WORDS.items() if re.search(words, question)]
    if not named and not re.search(r"养|动物", question):
        return None
    made = _made_goods(pages)
    guide = _find_page(pages, "动物")
    about = dict(_load_sections(int(guide["pageid"]))) if guide else {}
    rows, used = [], []
    for name in named or _ANIMAL_WORDS:
        page = _find_page(pages, name)
        facts = (page or {}).get("facts") or {}
        if not facts.get("产物"):
            continue
        price = facts.get("购买价格") or ""
        goods = []
        for product in facts["产物"].split():
            item = _find_page(pages, product)
            worth = ((item or {}).get("facts") or {}).get("sell_price")
            # 棕色蛋和蛋价格一样，不重复写。
            if worth and not product.startswith("棕色"):
                more = f"，做成{made[product][0]}卖 {made[product][1]}金" if product in made else ""
                goods.append(f"{product} {worth}金{more}")
        texts = [text for heading, text in _load_sections(int(page["pageid"])) if heading in ("简介", "产品", "生产")]
        said = [one.strip() for text in [*texts, about.get(name, "")] for one in re.split(r"[。\n]", text)]
        often = [one for one in said if re.search(r"每(?:天|周|个?星期|[两二三四七]天|\d天)[^，]*[产生下剪]|隔一天", one)]
        winter = [one for one in said if re.search(r"冬[季天].*(?:不会|概率)", one)]
        rows.append(
            f"{name}；"
            + (f"买价 {price}金" if re.match(r"\d", price) else "不能直接买，要用蛋孵化")
            + f"；至少要有{facts.get('建筑', '')}；{'；'.join(goods)}；{'。'.join(often[:1] + winter[:1])}"
        )
        used.append(page)
    if not rows:
        return None
    lines = [
        "【农场动物的收入】价格按普通品质算，不含职业加成。Wiki 没有给动物排名，也没写每种动物每天赚多少。",
        *rows,
        "回答时说明 Wiki 没有直接排名，再按多久产一次、产品卖价、买价和要什么建筑来比，不要自己算每天赚多少。",
    ]
    return "\n".join(lines), [*used, *filter(None, [_find_page(pages, "加工动物制品的收益")])]


def _fish_profit_note(plan: AskPlan, pages: list[dict]) -> tuple[str, list[dict]] | None:
    """钓什么鱼赚钱。按单价从高到低排，只能钓一次的传说鱼类单独列。"""
    groups = _hub_groups("Fish")
    found = []
    for page in _kind_pages(pages, "鱼"):
        facts = page.get("facts") or {}
        price = _sell_price(facts)
        if price and (not plan.seasons or _matches_season(facts, plan.seasons)) and _matches_place(facts, plan.place_marks):
            found.append((price[0], page))
    found.sort(key=lambda row: row[0], reverse=True)
    lines, used = [], []
    for label, names, size in (
        ("能反复钓的，从高到低排，只列前 12 种：", None, 12),
        ("传说鱼类，每个玩家每种只能钓一次：", groups.get("传说鱼类", []), 9),
        ("传说鱼类二代，只有齐先生的「大家族」任务期间能钓：", groups.get("传说鱼类二代", []), 9),
    ):
        legends = groups.get("传说鱼类", []) + groups.get("传说鱼类二代", [])
        rows = [page for _price, page in found if (_title(page) in names if names else _title(page) not in legends)]
        if rows:
            lines.append(label)
        for page in rows[:size]:
            facts = page["facts"]
            when = [f"{name} {facts[name]}" for name in ("时间", "天气") if facts.get(name)]
            lines.append("；".join([_row_note(page, "sell_price"), *when]))
            used.append(page)
    if not used:
        return None
    lead = f"【{'、'.join(plan.seasons)}鱼的单价】按普通品质算，不含职业加成。Wiki 只有单价，没写钓哪种鱼每天赚得最多。不含蟹笼抓的。"
    return "\n".join([lead, *lines]), used


def _find_page(pages: list[dict], title: str) -> dict | None:
    for page in pages:
        if _title(page) == title or page.get("title") == title:
            return page
    return None


# 问法里没有页面名，但答案就在这几页。
_TOPIC_PAGES = (
    (re.compile(r"开局|刚开始玩|新手|萌新"), ("新手指南",)),
    (re.compile(r"(?:打|杀|对付|击败).*史莱姆"), ("史莱姆（怪物）",)),
    (re.compile(r"[铜铁金铱]锭|矿锭|精炼石英"), ("熔炉",)),
    (re.compile(r"好感"), ("友谊",)),
    (re.compile(r"蓝色的鸡"), ("鸡",)),
    (re.compile(r"核桃.*(?:多少|几)"), ("完美",)),
    (re.compile(r"酿酒|果酒"), ("小桶",)),
    (re.compile(r"果酱"), ("罐头瓶",)),
)


# 玩家的叫法和 Wiki 的写法不同。
_SAME_NAMES = (("骷髅钥匙", "头骨钥匙"), ("潜水艇", "潜艇"), ("蓝鸡", "蓝色的鸡"), ("奶牛", "牛"), ("种籽", "种子"))
# 一个字的页面名平时不认，免得「鸡」配上「鸡舍」；整句就在问它时才认。
_SHORT_NAME = re.compile(r"(?:^|[买养头只条个颗])(鸡|鸭|牛|猪)(?=$|要|得|多|怎|在|哪|几|有|能|每|吃)")


# 「没钱咋整」问的是怎么赚钱。后面还接着别的事时不改，例如「没钱买背包怎么办」。
_NO_MONEY = re.compile(r"(?:没有?|缺)钱了?[，,\s]*(?:该|要)?(?:怎么办|怎么弄|怎么搞|咋办|咋整|咋弄)?[？?。！!\s]*$")


def _fix_villager_name(question: str) -> str:
    """村民名字写错一个字也认得，例如「阿比盖儿」。两个字的名字太短，容易认错，不处理。"""
    names = [name for names in _hub_groups("Villager").values() for name in names]
    if any(name in question for name in names):
        return question
    for name in names:
        size = len(name)
        for start in range(len(question) - size + 1 if size >= 3 else 0):
            part = question[start : start + size]
            if sum(a != b for a, b in zip(part, name)) == 1:
                return question.replace(part, name)
    return question


def _collect_notes(question: str) -> dict | None:
    for spoken, written in _SAME_NAMES:
        question = question.replace(spoken, written)
    question = _fix_villager_name(question)
    question, broke = _NO_MONEY.subn("怎么赚钱", question)
    if re.search(r"第一天.*(?:做|干)", question):
        question = question.replace("第一天", "开局")  # 不是在问「一天」有多长
    plan = understand_question(question)
    short = _SHORT_NAME.search(question)
    if short and not plan.subject_titles and not plan.compare:
        plan.subject_titles.append(short.group(1))
    if not plan.compare and not plan.metric:
        for asked, titles in _TOPIC_PAGES:
            if asked.search(question):
                plan.subject_titles += [title for title in titles if title not in plan.subject_titles]
    pages = _load_pages()
    gifts = _load_gift_items()
    blocks: list[str] = []
    used: list[dict] = []

    goods = _shop_goods() if plan.metric == "buy_price" and not plan.compare else {}
    tiers = _asked_gift_tiers(question)
    # 「大鸡舍」不能套用「鸡舍」页的价格，问句写的是更长的货物名时以货物表为准。
    longer = [name for name in _goods_in_question(question, goods, []) if name not in plan.subject_titles]
    # 「阿比盖尔喜欢哪些礼物」问的也是这个人的礼物，不是列名单。
    likes = bool(tiers) and any(
        gifts.get(int(page["pageid"])) for title in plan.subject_titles if (page := _find_page(pages, title))
    )
    named_item = bool(plan.subject_titles) and not plan.compare and (plan.intent != "list" or likes)
    priced_titles: list[str] = []
    others: list[dict] = []
    counting = (
        len(plan.kinds) == 1
        and not plan.metric
        and not plan.subject_titles
        and bool(_COUNT_WORDS.search(question))
    )
    profit = None
    by_goods = False
    if _PROFIT_WORDS.search(question) and not _NOT_PLANTING.search(question):
        crops = {name for names in _hub_groups("Crop").values() for name in names}
        making = not plan.subject_titles and not plan.kinds and re.search(r"怎么|如何|什么|方法", question)
        if "种" in question or "作物" in plan.kinds or crops & set(plan.subject_titles) or making:
            profit = _profit_note(plan, pages)
    if _PROFIT_WORDS.search(question) and not profit and not re.search(r"酿|加工|矿|塘|熏|作物", question):
        if plan.kinds == ["鱼"] or "钓" in question:
            one_fish = any(_is_fish(page) for title in plan.subject_titles if (page := _find_page(pages, title)))
            profit = None if one_fish else _fish_profit_note(plan, pages)
        elif not plan.kinds:
            profit = _animal_profit_note(question, pages)
        by_goods = bool(profit)
    room = _room()
    # 总数、价格、礼物这类已经整理出准确答案的题，不再附别的段落，免得干扰。
    exact = True
    # 每段要点对应的现成答案。每段都有时整题不用 AI，省额度，也不会写错。
    ready: list[str] = []
    # 点名了作物、动物或钓鱼的，按各自的办法答。
    starting = re.search(r"(?:开局|刚开始|新手|萌新).*(?:怎么|如何).*(?:赚|挣)钱", question)
    other = plan.kinds or "种" in question or _NOT_PLANTING.search(question) or set(plan.subject_titles) - {"新手指南"}
    first_money = _first_money_note(pages) if starting and not other else None
    listed = _list_note(question, plan.seasons, pages) or _people_note(question, pages)
    upgrade = _upgrade_note(question, pages)
    if listed or upgrade:
        note, page, answer = listed or upgrade
        blocks.append(note)
        used.append(page)
        ready.append(answer)
    elif first_money:
        blocks.append(first_money[0])
        used.extend(first_money[1])
    elif profit:
        # 手头没钱的人，不能推荐最贵的种子
        cheap = _cheap_crops(profit[0], pages) if broke and not plan.seasons else ""
        blocks.append(cheap or profit[0])
        used.extend(page for page in profit[1] if not cheap or _title(page) == "农作物" or f"：{_title(page)}；" in cheap)
        # 只问「怎么赚钱」时，种地是一条路，别的办法也要找。
        exact = bool(cheap) or by_goods or "种" in question or bool(plan.kinds or plan.subject_titles)
    elif counting and plan.kinds[0] in ("作物", "鱼") and not (plan.seasons or plan.places):
        note, hub, answer = _count_note(plan.kinds[0], question)
        blocks.append(note)
        ready.append(answer)
        used.extend(filter(None, [_find_page(pages, hub)]))
    elif named_item:
        for title in plan.subject_titles:
            page = _find_page(pages, title)
            shops = _own_shops(pages, page) if page and any(word in question for word in _OPEN_WORDS) else []
            hours_only = _only_asks(question, re.escape(title), _HOURS_TAIL)
            if hours_only and page and (page.get("facts") or {}).get("开放时间"):
                shops = [page]
            if shops:
                blocks.extend(_hours_note(shop, title) for shop in shops)
                ready.extend(_hours_answer(shop, title) if hours_only else "" for shop in shops)
                used.extend(shops)
                continue
            if not page or any(title in name for name in longer):
                continue
            priced = _price_note(page, plan.metric, goods) if plan.metric else None
            if priced:
                blocks.append(priced)
                priced_titles.append(title)
                ready.append(_price_answer(priced) if _only_asks(question, re.escape(title), _PRICE_TAIL) else "")
            elif tiers and gifts.get(int(page["pageid"])):
                note, sources = _gift_note(page, tiers, gifts, pages)
                blocks.append(note)
                ready.append(_gift_answer(note, title) if _only_asks(question, re.escape(title), _GIFT_TAIL) else "")
                used.extend(sources)
                continue
            else:
                others.append(page)
                continue
            used.append(page)
        # 商店货物表里直接写了价格的，不再附上没有价格的整页资料。
        for name in _goods_in_question(question, goods, priced_titles):
            blocks.append(_goods_block(name, goods))
            ready.append(_price_answer(blocks[-1]) if _only_asks(question, re.escape(name), _PRICE_TAIL) else "")
            used.extend(filter(None, (_find_page(pages, shop) for shop, _price in goods[name])))
        if not blocks:
            exact = False
            for page in others:
                note = _page_note(page, gifts, question, room // len(others))
                if _is_fish(page) and re.search(r"钓|哪|怎么", question):
                    note += "\n回答在哪里钓、怎么钓时，把季节、时间和天气也写上，不对就钓不到。"
                blocks.append(note)
                used.append(page)
    elif goods and not plan.kinds and _goods_in_question(question, goods, []):
        for name in _goods_in_question(question, goods, []):
            blocks.append(_goods_block(name, goods))
            ready.append(_price_answer(blocks[-1]) if _only_asks(question, re.escape(name), _PRICE_TAIL) else "")
            used.extend(filter(None, (_find_page(pages, shop) for shop, _price in goods[name])))
    elif plan.kinds:
        exact = bool(plan.compare or plan.metric or counting)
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
                if counting:
                    header += f"一共 {len(rows)} 种。" + ("不含蟹笼抓的。" if plan.kinds == ["鱼"] else "")
                if plan.metric:
                    side = "售出单价" if plan.metric == "sell_price" else "购买单价"
                    header += f"本题用{side}，金额单位一律写「金」。"
                blocks.append(header + "\n" + "\n".join(rows))
    else:
        exact = False
        found = [page for title in plan.subject_titles or plan.named_titles if (page := _find_page(pages, title))]
        for page in found:
            blocks.append(_page_note(page, gifts, question, room // len(found)))
            used.append(page)

    if plan.kinds == ["作物"] and plan.seasons and not exact:
        # 「冬季无法种植除……以外的农作物」这类限制写在季节页里。
        for season in plan.seasons:
            page = _find_page(pages, season)
            if page:
                blocks.append(_page_note(page, gifts, "农作物 种植", 1500))
                used.append(page)
    if not exact or not blocks:
        by_id = {int(page["pageid"]): page for page in pages}
        extra, pageids = _passages(question, {int(page["pageid"]) for page in used}, room // 2 if blocks else room)
        blocks += extra
        used += [by_id[pageid] for pageid in pageids]

    if not blocks:
        return None
    answer = "\n".join(ready) if len(ready) == len(blocks) and all(ready) else ""
    return {"notes": "\n\n".join(blocks), "sources": _sources(used), "answer": answer}


def notes_for_model(question: str, history: list | None = None) -> dict | None:
    """只检索当前这句的资料，不沿用上一问。

    数量、名单、价格、礼物、营业时间这些照抄就对的题，answer 里是现成的答案，不用再调用 AI。
    要比较、计算或讲做法的题，answer 是空的。"""
    return _collect_notes(question)
