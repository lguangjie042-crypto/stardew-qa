from __future__ import annotations

import re

from .db import connect
from .wiki import _cell_text, _headed_tables, _row_cells, _table_records, html_to_text

STRUCTURE_VERSION = "v9"

LEAD_HEADING = "简介"
LEAD_TABLE_HEADING = "总表"
_SKIP_QA_HEADINGS = {
    "目录",
    "历史",
    "参考",
    "参考资料",
    "引用",
    "外部链接",
    "画廊",
    "趣闻",
    "肖像",
    "设定演变",
}
_GIFT_HEADINGS = {
    "最爱": "loved_gifts",
    "喜欢": "liked_gifts",
    "一般": "neutral_gifts",
    "不喜欢": "disliked_gifts",
    "讨厌": "hated_gifts",
}
_INFOBOX_FIELDS = {
    "种子": "seed",
    "成熟需": "grow_days",
    "季节": "season",
    "生日": "birthday",
    "居住于": "lives_in",
    "详细地址": "address",
    "可结婚对象": "marriage",
}
_GIFT_INFOBOX = {
    "最爱的礼物": "loved_gifts",
    "喜欢的礼物": "liked_gifts",
    "讨厌的礼物": "hated_gifts",
}
_GOLD = re.compile(r"(\d[\d,]*)\s*金")
_QUALITY_FIELDS = ("sell_price", "sell_price_silver", "sell_price_gold", "sell_price_iridium")
_QUALITY_ICONS = {
    "Silver Quality Icon": "sell_price_silver",
    "Gold Quality Icon": "sell_price_gold",
    "Iridium Quality Icon": "sell_price_iridium",
}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _first_int(text: str) -> str:
    match = re.search(r"\d+", text or "")
    return match.group(0) if match else ""


def _outer_table(html: str, marker: str) -> str:
    start = html.find(marker)
    if start < 0:
        return ""
    open_at = html.rfind("<table", 0, start)
    if open_at < 0:
        return ""
    depth = 0
    for match in re.finditer(r"<(/?)table\b[^>]*>", html[open_at:], flags=re.I):
        if match.group(1):
            depth -= 1
            if depth == 0:
                return html[open_at : open_at + match.end()]
        else:
            depth += 1
    return ""


def _gold_values(text: str) -> list[str]:
    return [value.replace(",", "") for value in _GOLD.findall(text or "")]


def _sell_prices(html: str, facts: dict[str, str]) -> dict[str, str]:
    """售价表按星级图标取普通、银星、金星、铱星四档；没有分档的只给普通价。"""
    # 松露页的「基础售价」是松露油的价，信息栏「售出价格」写全四档时以它为准。
    listed = _gold_values(facts.get("售出价格") or "")
    if len(listed) == 4:
        return dict(zip(_QUALITY_FIELDS, listed))
    box = _outer_table(html, 'id="infoboxtable"')
    mark = box.find("基础售价")
    if mark >= 0:
        prices: dict[str, str] = {}
        table = re.search(r"<table\b.*?</table>", box[mark:], flags=re.I | re.S)
        for row in re.split(r"<tr\b[^>]*>", table.group(0))[1:] if table else []:
            values = _gold_values(_cell_text(row))
            if values:
                field = next((name for icon, name in _QUALITY_ICONS.items() if icon in row), "sell_price")
                prices.setdefault(field, values[0])
        if "sell_price" in prices:
            return prices
        values = _gold_values(_cell_text(box[mark:]))
        if values:
            return {"sell_price": values[0]}
    values = listed or _gold_values(facts.get("价格") or "")
    return {"sell_price": values[0]} if values else {}


def _infobox_pairs(html: str) -> list[tuple[str, str]]:
    table = _outer_table(html, 'id="infoboxtable"')
    if not table:
        return []
    inner = re.sub(r"^<table\b[^>]*>|</table>$", "", table, flags=re.I | re.S)
    pairs: list[tuple[str, str]] = []
    token = re.compile(r"<(/?)tr\b[^>]*>", re.I)
    depth = 0
    row_start = None
    table_depth = 0
    for match in token.finditer(inner):
        # Nested tables still use tr; keep only rows of the outer infobox table.
        preceding = inner[: match.start()]
        table_depth = len(re.findall(r"<table\b", preceding, flags=re.I)) - len(
            re.findall(r"</table>", preceding, flags=re.I)
        )
        if table_depth:
            continue
        if not match.group(1):
            if depth == 0:
                row_start = match.end()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0 and row_start is not None:
                cells = _row_cells(inner[row_start : match.start()])
                texts = [_clean(text) for _tag, text in cells if _clean(text)]
                if len(texts) >= 2:
                    pairs.append((texts[0], texts[1]))
                elif len(texts) == 1:
                    pairs.append((texts[0], ""))
                row_start = None
    return pairs


def _gift_names(records: list[dict[str, str]]) -> list[str]:
    names: list[str] = []
    for record in records:
        name = _clean(record.get("名称") or "")
        if not name or name.startswith("所有"):
            continue
        if name not in names:
            names.append(name)
    return names


def _names_from_text(text: str) -> list[str]:
    names: list[str] = []
    for part in re.split(r"\s+", _clean(text)):
        part = part.strip("，,、")
        if len(part) < 2 or part in names:
            continue
        names.append(part)
    return names


def _without_tables(html: str) -> str:
    kept: list[str] = []
    depth = last = 0
    for match in re.finditer(r"<(/?)table\b[^>]*>", html, flags=re.I):
        if depth == 0:
            kept.append(html[last : match.start()])
        depth = max(0, depth - 1) if match.group(1) else depth + 1
        last = match.end()
    if depth == 0:
        kept.append(html[last:])
    return "".join(kept)


def _lead_html(html: str) -> str:
    for match in re.finditer(r"<h[2-3]\b[^>]*>(.*?)</h[2-3]>", html, flags=re.I | re.S):
        if _clean(_cell_text(match.group(1))) != "目录":
            return html[: match.start()]
    return html


_LEAD_PART = re.compile(r"<p\b[^>]*>(.*?)</p>|<li\b([^>]*)>(.*?)(?=</?li\b)", re.I | re.S)


def _lead_text(html: str) -> str:
    """第一个正文标题之前的段落和列表。怎么获得、怎么进入，Wiki 多半写在这里。"""
    texts = []
    for match in _LEAD_PART.finditer(_without_tables(_lead_html(html))):
        if re.search(r"toclevel|gallerybox", match.group(2) or ""):
            continue
        text = _clean(html_to_text(match.group(1) or match.group(3) or ""))
        if text:
            texts.append(text if match.group(1) else f"- {text}")
    return "\n".join(texts)


def _lead_table(html: str) -> str:
    """「水果」「戒指」这类页面没有小节，名单表格就放在开头。一行一种，写明每一栏是什么。"""
    lines = []
    for _heading, attrs, inner in _headed_tables(_lead_html(html)):
        headers, records = _table_records(inner)
        if "wikitable" not in attrs.lower() or "名称" not in headers:
            continue
        for record in records:
            name = _clean(record.get("名称") or "")
            if name and "(+10%)" not in name:
                cells = [f"{key} {_clean(value)}" for key, value in record.items() if key != "名称"]
                lines.append(f"{name}：{'；'.join(cells)}")
    return "\n".join(lines)


# Wiki 只用小图标表示这些货币，转成文字时图标没了，「50 齐钻」会变成「50」。
_CURRENCY_ICONS = {
    "Qi Gem": "齐钻",
    "Calico Egg": "卡利科三花蛋",
    "QiCoin": "齐币",
    "Token": "星星币",
    "Golden Walnut": "金色核桃",
}
_CURRENCY = re.compile(
    rf'<img\b[^>]*\balt="({"|".join(_CURRENCY_ICONS)})\.png"[^>]*>((?:&#32;|&#160;|&nbsp;|\s|</a>)*)(\d[\d,]*)',
    re.I,
)


def _name_currency(html: str) -> str:
    names = {icon.lower(): name for icon, name in _CURRENCY_ICONS.items()}
    return _CURRENCY.sub(lambda found: f"{found[2]}{found[3]} {names[found[1].lower()]}", html)


def _same_currency_once(text: str) -> str:
    """原文图标后面有时已经写了货币名，去掉重复的一个。"""
    return re.sub(rf"({'|'.join(_CURRENCY_ICONS.values())})\s*个?\s*\1", r"\1", text)


def _sections(html: str) -> list[dict]:
    html = _name_currency(html)
    matches = list(re.finditer(r"<h([2-3])\b[^>]*>", html, flags=re.I))
    sections: list[dict] = []
    lead = _lead_text(html)
    if lead:
        sections.append({"heading": LEAD_HEADING, "level": 2, "text": lead, "use_for_qa": 1})
    table = _lead_table(html)
    if table:
        sections.append({"heading": LEAD_TABLE_HEADING, "level": 2, "text": table, "use_for_qa": 1})
    for index, match in enumerate(matches):
        level = int(match.group(1))
        close = re.search(r"</h[2-3]>", html[match.end() :], flags=re.I)
        if not close:
            continue
        heading = _clean(_cell_text(html[match.end() : match.end() + close.start()]))
        if not heading:
            continue
        body_start = match.end() + close.end()
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(html)
        text = html_to_text(html[body_start:body_end])
        sections.append(
            {
                "heading": heading,
                "level": level,
                "text": text,
                "use_for_qa": 0 if heading in _SKIP_QA_HEADINGS else 1,
            }
        )
    for section in sections:
        section["text"] = _same_currency_once(section["text"])
    return sections


def parse_wiki_structure(html: str) -> dict:
    facts: dict[str, str] = {}
    items: dict[str, list[str]] = {field: [] for field in _GIFT_HEADINGS.values()}
    for label, value in _infobox_pairs(html or ""):
        if label and value and label not in facts and label not in {"信息"}:
            facts[label] = value
        field = _INFOBOX_FIELDS.get(label)
        if field and value and field not in facts:
            if field == "grow_days":
                facts[field] = _first_int(value) or value
            else:
                facts[field] = value
        gift_field = _GIFT_INFOBOX.get(label)
        if gift_field and value and not items[gift_field]:
            items[gift_field] = _names_from_text(value)
        if label == "地址" and value and "address" not in facts:
            facts["address"] = value
        if label == "位置" and value and "lives_in" not in facts:
            facts["lives_in"] = value

    facts.update(_sell_prices(html or "", facts))

    for heading, _attrs, inner in _headed_tables(html or ""):
        field = _GIFT_HEADINGS.get(heading)
        if not field:
            continue
        _headers, records = _table_records(inner)
        names = _gift_names(records)
        if names:
            items[field] = names

    return {
        "facts": facts,
        "items": {key: value for key, value in items.items() if value},
        "sections": _sections(html or ""),
    }


def store_page_structure(pageid: int, html: str, conn=None) -> None:
    parsed = parse_wiki_structure(html or "")
    own = conn is None
    if own:
        conn = connect()
    conn.execute("DELETE FROM wiki_facts WHERE pageid=?", (pageid,))
    conn.execute("DELETE FROM wiki_fact_items WHERE pageid=?", (pageid,))
    conn.execute("DELETE FROM wiki_sections WHERE pageid=?", (pageid,))
    conn.executemany(
        "INSERT INTO wiki_facts(pageid, field, value) VALUES (?, ?, ?)",
        [(pageid, field, value) for field, value in parsed["facts"].items()],
    )
    item_rows = []
    for field, names in parsed["items"].items():
        for index, name in enumerate(names):
            item_rows.append((pageid, field, name, index))
    conn.executemany(
        "INSERT INTO wiki_fact_items(pageid, field, item, sort) VALUES (?, ?, ?, ?)",
        item_rows,
    )
    conn.executemany(
        """
        INSERT INTO wiki_sections(pageid, sort, heading, level, text, use_for_qa)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                pageid,
                index,
                section["heading"],
                section["level"],
                section["text"],
                section["use_for_qa"],
            )
            for index, section in enumerate(parsed["sections"])
        ],
    )
    if own:
        conn.commit()
        conn.close()


def store_pages_structure(pages: list[dict], conn=None) -> int:
    own = conn is None
    if own:
        conn = connect()
    stored = 0
    for page in pages:
        pageid = int(page.get("pageid") or 0)
        if not pageid:
            continue
        store_page_structure(pageid, page.get("html") or "", conn=conn)
        stored += 1
    if own:
        conn.commit()
        conn.close()
    return stored


def rebuild_wiki_structure() -> int:
    conn = connect()
    rows = conn.execute(
        "SELECT pageid, html FROM wiki_pages WHERE html IS NOT NULL AND html != ''"
    ).fetchall()
    stored = 0
    for row in rows:
        store_page_structure(int(row["pageid"]), row["html"] or "", conn=conn)
        stored += 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('wiki_structure', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"{STRUCTURE_VERSION}:{stored}",),
    )
    conn.commit()
    conn.close()
    return stored


def ensure_wiki_structure() -> int:
    conn = connect()
    pages = conn.execute(
        "SELECT COUNT(*) FROM wiki_pages WHERE html IS NOT NULL AND html != ''"
    ).fetchone()[0]
    stamp = conn.execute("SELECT value FROM meta WHERE key='wiki_structure'").fetchone()
    conn.close()
    if pages and stamp and stamp["value"] == f"{STRUCTURE_VERSION}:{pages}":
        return 0
    if not pages:
        return 0
    return rebuild_wiki_structure()


def main() -> None:
    from .db import init_db

    init_db()
    stored = rebuild_wiki_structure()
    print(f"已整理 {stored} 篇 Wiki 的结构化资料。展示用 HTML 没有改动。")


if __name__ == "__main__":
    main()
