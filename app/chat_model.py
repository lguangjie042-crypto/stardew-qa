"""写答案的大模型。CHAT_PROVIDER=cloud 用云端接口，否则用本机 Ollama。

这里只收到系统提示、用户这一句问题和 Wiki 要点，不带用户名、邮箱和聊天记录。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator

import httpx

from .db import connect

MAX_TOKENS = 1000
PLAIN_TEXT = "只用普通文字回答，不要用 Markdown 符号。"  # 网页会原样显示星号和井号
BUSY = "小谷暂时连不上，请过一会儿再试。"
NO_QUOTA = (
    "本站不盈利，小谷的模型额度暂时用完了，这个问题要等额度补上才能回答。"
    "数量、名单、价格、送礼喜好和营业时间，现在还能照常查。"
)
QUOTA_RECHECK = 600  # 秒
log = logging.getLogger("uvicorn.error")
# 所有提问共用，不用每次重新建立加密连接。
_http = httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0), limits=httpx.Limits(keepalive_expiry=60))


class ChatError(Exception):
    """message 可以直接给用户看；真正的原因只写进日志。"""

    def __init__(self, message: str = BUSY, retry: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retry = retry


def quota_out() -> bool:
    """额度是不是用完了。记在数据库里，重启也不忘，直到有一次真的答成了。"""
    return bool(_quota_row())


def _quota_row() -> str:
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='quota_out'").fetchone()
        return row["value"] if row else ""
    finally:
        conn.close()


def _note_quota(out: bool) -> None:
    """记下额度用完了没有；用完时存的是最近一次确认的时间。"""
    conn = connect()
    try:
        if out:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('quota_out', ?)", (str(int(time.time())),))
        else:
            conn.execute("DELETE FROM meta WHERE key='quota_out'")
        conn.commit()
    except sqlite3.Error as error:  # 只影响提示，不能耽误回答
        log.error("额度状态没存上：%s", type(error).__name__)
    finally:
        conn.close()


def recheck_quota() -> None:
    """额度用完后，隔一阵发一个字试试，补上了就撤掉提示。没补上时不花钱。"""
    since = _quota_row()
    if not since or time.time() - int(since) < QUOTA_RECHECK or unavailable():
        return
    _note_quota(True)  # 先更新时间，同时打开的几个页面不会一起去试
    try:
        for _ in _cloud("只回复一个字。", "好", max_tokens=1):
            pass
    except ChatError:
        pass


def _setting(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def provider() -> str:
    return "cloud" if _setting("CHAT_PROVIDER").lower() == "cloud" else "ollama"


def cloud_model() -> str:
    return _setting("CLOUD_MODEL", "qwen3.8-flash")


def _cloud_url() -> str:
    """返回接口地址；没填好或不是加密连接就返回空。"""
    base = _setting("CLOUD_BASE_URL").rstrip("/")
    local = base.startswith(("http://127.0.0.1", "http://localhost"))
    if "{" in base or not (base.startswith("https://") or local):
        return ""
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def unavailable() -> str:
    """能用就返回空，否则返回给用户看的说明。"""
    if provider() == "cloud":
        if _cloud_url() and _setting("CLOUD_API_KEY"):
            return ""
        log.error("云端模型没配好：检查 .env 里的 CLOUD_API_KEY 和 CLOUD_BASE_URL（要以 https:// 开头）")
        return BUSY
    from .rag import _model_ready, chat_model_name, ollama_model_names

    names = ollama_model_names()
    if names and _model_ready(names, chat_model_name()):
        return ""
    return "本地模型还没准备好，暂时不能根据 Wiki 资料计算。"


def stream(system: str, user: str) -> Iterator[str]:
    """一段一段给出答案，出错抛 ChatError。"""
    if provider() == "ollama":
        yield from _ollama(system, user)
        return
    for last in (False, True):
        started = False
        try:
            for text in _cloud(system, user):
                started = True
                yield text
            return
        except ChatError as error:
            # 已经显示了一部分就不能重来，否则内容会重复。
            if last or started or not error.retry:
                raise
        time.sleep(1)


def _ollama(system: str, user: str) -> Iterator[str]:
    from .rag import _chat

    try:
        model = _chat()
        model.num_predict = 700
        model.num_ctx = 8192
        for chunk in model.stream([("system", system), ("human", user)]):
            if isinstance(chunk.content, str) and chunk.content:
                yield chunk.content
    except Exception as error:
        log.error("本地模型出错：%s", type(error).__name__)
        raise ChatError("本地模型这次没有回答出来，请再问一次。") from error


def _cloud(system: str, user: str, max_tokens: int = MAX_TOKENS) -> Iterator[str]:
    body = {
        "model": cloud_model(),
        "messages": [{"role": "system", "content": system + PLAIN_TEXT}, {"role": "user", "content": user}],
        "stream": True,
        "temperature": 0,
        "max_completion_tokens": max_tokens,
        "enable_thinking": False,
    }
    headers = {"Authorization": f"Bearer {_setting('CLOUD_API_KEY')}"}
    finished = ""
    try:
        with _http.stream("POST", _cloud_url(), json=body, headers=headers) as response:
            if response.status_code != 200:
                response.read()
                raise _failure(response.status_code, response.text)
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    finished = finished or "stop"
                    break
                event = json.loads(data)
                if event.get("error"):
                    raise _failure(200, data)
                for choice in event.get("choices") or []:
                    text = (choice.get("delta") or {}).get("content")
                    if text:
                        yield text
                    finished = choice.get("finish_reason") or finished
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        log.error("云端模型连接出错：%s", type(error).__name__)
        # RemoteProtocolError 多半是留着的连接已经被对方关了，重连一次就好。
        again = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError)
        raise ChatError(retry=isinstance(error, again)) from error
    if not finished:
        log.error("云端模型的回答中途断开")
        raise ChatError()
    if quota_out():
        _note_quota(False)
    if finished == "length" and max_tokens == MAX_TOKENS:
        log.warning("云端模型的回答超过 %s token，被截断", MAX_TOKENS)


def _failure(status: int, text: str) -> ChatError:
    try:
        data = json.loads(text)
        detail = data.get("error") or data
        code = str(detail.get("code") or detail.get("type") or "")
    except (ValueError, AttributeError):
        code = ""
    lowered = code.lower()
    # 只记状态和错误码：原文里可能带着用户的问题。
    log.error("云端模型返回错误：HTTP %s %s", status, code[:80])
    if "datainspection" in lowered.replace("_", ""):
        return ChatError("这个问题小谷没法回答，请换个说法，只问星露谷里的事。")
    if any(mark in lowered for mark in ("arrearage", "freetieronly", "insufficient_quota")):
        log.error("百炼账号欠费或免费额度用完，请到阿里云控制台处理")
        _note_quota(True)
        return ChatError(NO_QUOTA)
    return ChatError(retry=status == 429 or status >= 500)
