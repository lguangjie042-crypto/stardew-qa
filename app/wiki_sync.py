"""从官方 Wiki 更新资料：在后台进行，只下载改过的条目，边下边存。"""

from __future__ import annotations

import logging
import threading
import time

import httpx

from . import wiki
from .db import connect

SAVE_EVERY = 10  # 攒够这么多条就存一次，中途停下也不白下
GIVE_UP_AFTER = 5  # 连着这么多条下载不了，就当是断网了
PAUSE = 0.12  # 每条之间停一下，别给对方添麻烦
BLOCKED = "官方 Wiki 要求真人验证，不让程序下载，这次没法同步。现有资料不受影响。"
OFFLINE = "连不上官方 Wiki，请检查网络后再试。"
log = logging.getLogger("uvicorn.error")

_lock = threading.Lock()
_state: dict = {"running": False, "text": "", "error": ""}


class SyncError(Exception):
    """文字可以直接给管理员看。"""


def state() -> dict:
    with _lock:
        return dict(_state)


def _say(text: str) -> None:
    with _lock:
        _state["text"] = text


def start() -> bool:
    """在后台开始；已经在同步就返回 False。"""
    with _lock:
        if _state["running"]:
            return False
        _state.update(running=True, text="正在列出条目…", error="")
    threading.Thread(target=_work, name="wiki-sync", daemon=True).start()
    return True


def _work() -> None:
    text = error = ""
    try:
        text = run()
    except SyncError as problem:
        error = str(problem)
    except Exception:
        log.exception("同步官方 Wiki 出错")
        error = "同步时出错了，详细原因在服务器日志里。已经存下的条目还在。"
    with _lock:
        _state.update(running=False, text=text, error=error)


def _check(response: httpx.Response) -> None:
    """每个回复都先看一眼：被拦就马上停，不重试也不绕开。"""
    if response.status_code == 403 or "cf-mitigated" in response.headers:
        raise SyncError(BLOCKED)
    if response.status_code >= 400:
        response.raise_for_status()


def run() -> str:
    """返回给管理员看的结果；做不下去就抛 SyncError。"""
    with wiki._client() as client:
        client.event_hooks = {"response": [_check]}
        try:
            groups = wiki.collect_group_map(client)
            latest = _latest_versions(client, [*wiki.load_core_titles(), *groups])
        except (httpx.HTTPError, ValueError) as error:
            log.error("列出官方 Wiki 条目失败：%s", type(error).__name__)
            raise SyncError(OFFLINE) from error
        saved = _saved_versions()
        if not latest or len(latest) < len(saved) / 2:
            raise SyncError("官方 Wiki 给出的条目太少，像是没列全，这次先不同步。")
        wiki.set_group_map(groups)
        todo = [page for page in latest.values() if saved.get(page["pageid"]) != page["lastrevid"]]
        changed, failed = _download(client, todo)
    _finish(complete=not failed)
    if failed:
        return f"更新了 {changed} 条，有 {failed} 条没下载下来，再点一次会接着补。"
    return f"同步完成，更新了 {changed} 条。" if changed else "同步完成，资料已经是最新的。"


def _latest_versions(client: httpx.Client, titles: list[str]) -> dict[int, dict]:
    """每个条目现在的版本号，一次问 40 个。"""
    unique = list(dict.fromkeys(titles))
    found: dict[int, dict] = {}
    for i in range(0, len(unique), 40):
        params = {
            "action": "query",
            "titles": "|".join(unique[i : i + 40]),
            "redirects": "1",
            "prop": "info",
            "format": "json",
        }
        data = client.get(wiki.WIKI_API, params=params).json()
        for page in data.get("query", {}).get("pages", {}).values():
            if "missing" not in page and page.get("lastrevid"):
                found[page["pageid"]] = page
        _say(f"正在比对版本，已看 {min(i + 40, len(unique))}/{len(unique)} 条…")
        time.sleep(PAUSE)
    return found


def _saved_versions() -> dict[int, int | None]:
    conn = connect()
    rows = conn.execute("SELECT pageid, lastrevid FROM wiki_pages").fetchall()
    conn.close()
    return {row["pageid"]: row["lastrevid"] for row in rows}


def _download(client: httpx.Client, todo: list[dict]) -> tuple[int, int]:
    batch: list[dict] = []
    changed = failed = in_a_row = 0

    def save() -> None:
        nonlocal changed
        if batch:
            wiki.upsert_pages(batch)
            wiki.clear_title_cache()
            changed += len(batch)
            batch.clear()

    try:
        for number, page in enumerate(todo, 1):
            _say(f"正在同步，已完成 {number - 1}/{len(todo)} 条…")
            try:
                parsed = wiki._parse_page(client, page["title"])
            except ValueError:
                parsed = None
            if not parsed:
                failed, in_a_row = failed + 1, in_a_row + 1
                if in_a_row >= GIVE_UP_AFTER:
                    save()
                    raise SyncError(f"下载中断了，已经存下 {changed} 条。检查网络后再点一次，会接着下载。")
                continue
            in_a_row = 0
            record = wiki.record_from_parse(parsed)
            if record:  # 太短的重定向页之类不收
                batch.append({**record, "lastrevid": page["lastrevid"]})
            if len(batch) >= SAVE_EVERY:
                save()
            time.sleep(PAUSE)
    finally:
        save()
    return changed, failed


def _finish(complete: bool) -> None:
    conn = connect()
    for en_title, zh_title in wiki.ZH_TITLES.items():
        conn.execute("UPDATE wiki_pages SET display_title=? WHERE title=?", (zh_title, en_title))
    conn.commit()
    conn.close()
    wiki.recategorize_all()
    wiki.clear_title_cache()
    if complete:
        wiki.mark_synced()
