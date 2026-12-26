from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

GAME_HINTS = (
    "怎么", "如何", "什么", "哪些", "哪里", "谁", "为什么", "哪", "吗", "么",
    "作物", "种子", "村民", "礼物", "钓鱼", "温室", "wiki", "星露谷",
    "卖", "多少", "价格", "售价", "钱",
)

_CALC_SYSTEM = (
    "你是星露谷问答助手小谷。只根据本次要点回答用户这一句问题。"
    "只回答问题里问到的内容。问题没问总和、相加、比较、计数时，不要自行做这些计算。"
    "问题明确要求比较、相加或计数时，再根据要点计算，并写出用到的原始数字。"
    "不要写要点里没有的名称，不要写英文，不要另起一份名单。"
    "与星露谷物语维基无关的要求，直接说明只回答维基问题。"
)
_CALC_USER = "问题：{question}\n\n要点：\n{notes}\n\n请只回答这一句问题："


def _prefer_ollama() -> bool:
    """问答默认交给本地模型计算。"""
    return os.getenv("ASK_PREFER_OLLAMA", "1").strip().lower() in {"1", "true", "yes", "on"}


def _ollama_chat_ready() -> bool:
    try:
        from .rag import _model_ready, chat_model_name, ollama_model_names

        names = ollama_model_names()
        return bool(names) and _model_ready(names, chat_model_name())
    except Exception:
        return False


def _off_topic_reply(question: str) -> str | None:
    compact = re.sub(r"[\s\W_]+", "", question, flags=re.UNICODE)
    if len(question) < 2 or len(compact) < 2:
        return "请把问题写完整，例如「第一年怎么赚钱」或某个村民的名字。"
    if len(compact) >= 4 and len(set(compact.lower())) <= 2:
        return "这串字我看不出在问什么。说一件星露谷里的具体事就好，比如种田、送礼或下矿。"
    if re.fullmatch(r"[a-zA-Z0-9]{1,16}", compact) and compact.lower() not in {"stardew", "wiki", "joja"}:
        return "我只回答星露谷物语相关的问题。用中文说说你想查什么吧。"
    if not re.search(r"[\u4e00-\u9fff]", question) and not any(k.lower() in question.lower() for k in GAME_HINTS):
        return "这不太像星露谷的问题。可以问攻略、村民、作物或地点。"
    lowered = question.lower()
    asks_for_code = "代码" in question or any(
        mark in lowered for mark in ("python", "javascript", "编程", "贪吃蛇")
    )
    if asks_for_code and any(word in question for word in ("写", "给我", "生成", "来一个", "帮我")):
        return "我只回答星露谷物语维基里的问题。写代码这类要求我这边不处理。"
    return None


def _retrieve(question: str, history: list | None = None) -> dict | None:
    from .wiki_query import notes_for_model

    packed = notes_for_model(question, history)
    if packed and packed.get("notes"):
        return packed
    return None


def _model_answer(question: str, notes: str, history: list | None = None) -> str | None:
    try:
        from langchain_core.output_parsers import StrOutputParser
        from langchain_core.prompts import ChatPromptTemplate

        from .rag import (
            _chat,
            _model_ready,
            chat_model_name,
            history_block,
            ollama_model_names,
            sticks_to_source,
        )

        names = ollama_model_names()
        if names is None or not _model_ready(names, chat_model_name()):
            return None
        model = _chat()
        model.num_predict = 700
        model.num_ctx = 8192
        prompt = ChatPromptTemplate.from_messages(
            [("system", _CALC_SYSTEM), ("human", _CALC_USER)]
        )
        text = (prompt | model | StrOutputParser()).invoke(
            {"question": question, "notes": notes}
        ).strip()
    except Exception:
        return None
    if not text or not sticks_to_source(text, notes, question):
        return None
    return text


def _model_answer_stream(question: str, notes: str, history: list | None = None):
    holder = {"ok": False, "text": ""}

    def dead():
        return iter(())

    try:
        from langchain_core.output_parsers import StrOutputParser
        from langchain_core.prompts import ChatPromptTemplate

        from .rag import (
            _chat,
            _model_ready,
            chat_model_name,
            history_block,
            ollama_model_names,
            sticks_to_source,
        )

        names = ollama_model_names()
        if names is None or not _model_ready(names, chat_model_name()):
            return holder, dead()
        model = _chat()
        model.num_predict = 700
        model.num_ctx = 8192
        prompt = ChatPromptTemplate.from_messages(
            [("system", _CALC_SYSTEM), ("human", _CALC_USER)]
        )
        chain = prompt | model | StrOutputParser()
        variables = {"question": question, "notes": notes}
        buf: list[str] = []

        def gen():
            try:
                for chunk in chain.stream(variables):
                    buf.append(chunk)
                    yield chunk
            except Exception:
                return
            text = "".join(buf).strip()
            holder["text"] = text
            holder["ok"] = bool(text) and sticks_to_source(text, notes, question)

        return holder, gen()
    except Exception:
        return holder, dead()


def answer_question(question: str, offset: int = 0, history: list | None = None) -> dict:
    question = question.strip()
    off = _off_topic_reply(question)
    if off:
        return {"answer": off, "sources": [], "mode": "off"}
    if not _ollama_chat_ready():
        return {
            "answer": "本地模型还没准备好，暂时不能根据 Wiki 资料计算。",
            "sources": [],
            "mode": "off",
        }
    packed = _retrieve(question, history)
    if not packed:
        return {
            "answer": "Wiki 里没有检索到能回答这句的资料。换个作物、村民或地点名称再问。",
            "sources": [],
            "mode": "off",
        }
    answer = _model_answer(question, packed["notes"], history)
    if not answer:
        return {
            "answer": "本地模型这次没有根据 Wiki 资料算出结果。请再问一次。",
            "sources": packed.get("sources") or [],
            "mode": "off",
        }
    return {"answer": answer, "sources": packed.get("sources") or [], "mode": "ollama"}


def stream_answer(question: str, offset: int = 0, history: list | None = None):
    history = history or []
    question = question.strip()
    off = _off_topic_reply(question)
    if off:
        yield {"kind": "meta", "mode": "off", "sources": []}
        yield {"kind": "delta", "text": off}
        yield {"kind": "done"}
        return

    if not _ollama_chat_ready():
        yield {"kind": "meta", "mode": "off", "sources": []}
        yield {"kind": "delta", "text": "本地模型还没准备好，暂时不能根据 Wiki 资料计算。"}
        yield {"kind": "done"}
        return

    yield {"kind": "status", "text": "小谷正在 Wiki 里检索相关资料…"}
    packed = _retrieve(question, history)
    if not packed:
        yield {"kind": "meta", "mode": "off", "sources": []}
        yield {
            "kind": "delta",
            "text": "Wiki 里没有检索到能回答这句的资料。换个作物、村民或地点名称再问。",
        }
        yield {"kind": "done"}
        return

    sources = packed.get("sources") or []
    yield {"kind": "meta", "mode": "ollama", "sources": sources}
    yield {"kind": "status", "text": "小谷正在根据资料计算…"}
    holder, gen = _model_answer_stream(question, packed["notes"], history)
    for chunk in gen:
        yield {"kind": "delta", "text": chunk}
    if holder.get("ok"):
        yield {"kind": "done", "sources": sources}
        return
    yield {
        "kind": "replace",
        "text": "本地模型这次没有根据 Wiki 资料算出结果。请再问一次。",
        "mode": "off",
        "sources": [],
    }
    yield {"kind": "done"}
