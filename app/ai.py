from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

from . import answer_cache, chat_model
from .limits import RateLimited

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

GAME_HINTS = (
    "怎么", "如何", "什么", "哪些", "哪里", "谁", "为什么", "哪", "吗", "么",
    "作物", "种子", "村民", "礼物", "钓鱼", "温室", "wiki", "星露谷",
    "卖", "多少", "价格", "售价", "钱",
)

_CALC_SYSTEM = (
    "你是星露谷问答助手小谷。只根据本次给出的 Wiki 资料回答用户这一句问题。"
    "第一句直接回答问题，再补上不说就会误导人的条件，不要扯到别的话题。"
    "除了要列全名单和步骤的问题，一般不超过 150 字。"
    "问怎么获得、怎么解锁、怎么去、需要什么时，把资料里写到的前提条件、材料、花费和主要途径写全。"
    "问多少钱时写明在哪里买；建造和升级还要写材料。问几点开门时，开门、关门时间和休息日都写。"
    "问有哪些时，把资料里符合条件的名称列全。资料有好几段时，只用和问题对得上的那几段。"
    "问题没问总和、相加、比较、计数时，不要自行做这些计算。"
    "问题明确要求比较、相加或计数时，再根据资料计算，并写出用到的原始数字。"
    "不要写资料里没有的名称和数字，不要写英文，不要另起一份名单，不要评论资料本身。"
    "问有多少种时，第一句直接写资料里给出的总数。"
    "资料里没有答案时，说 Wiki 资料里没有查到，不要用自己的记忆补。"
    "与星露谷物语维基无关的要求，直接说明只回答维基问题。"
)
_CALC_USER = "问题：{question}\n\nWiki 资料：\n{notes}\n\n请只回答这一句问题："
_REDO = "\n上一稿写了资料里没有的内容：{bad}。这次不要再写这些，只用上面的 Wiki 资料重新回答。"


def _prefer_ollama() -> bool:
    """问答默认交给本地模型计算。"""
    return os.getenv("ASK_PREFER_OLLAMA", "1").strip().lower() in {"1", "true", "yes", "on"}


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


def _model_answer_stream(question: str, notes: str, avoid: list[str] | None = None):
    """返回（结果, 逐段文字）。读完后看结果：ok 表示通过校验，error 是给用户看的出错说明。

    bad 是答案里有、资料里没有的数字和名称；重写时把它们作为 avoid 传进来。"""
    result = {"ok": False, "text": "", "error": "", "bad": []}
    asked = _CALC_USER.format(question=question, notes=notes)
    if avoid:
        asked += _REDO.format(bad="、".join(avoid[:12]))

    def pieces():
        from .rag import unsupported

        parts: list[str] = []
        try:
            for part in chat_model.stream(_CALC_SYSTEM, asked):
                parts.append(part)
                yield part
        except chat_model.ChatError as error:
            result["error"] = error.message
            return
        text = "".join(parts).strip()
        result["text"] = text
        result["bad"] = unsupported(text, notes, question)
        result["ok"] = bool(re.search(r"\w", text)) and not result["bad"]

    return result, pieces()


def answer_question(question: str, offset: int = 0, history: list | None = None, spend=None) -> dict:
    """一次给出完整答案，流程和流式版完全相同。"""
    reply = {"answer": "", "sources": [], "mode": "off"}
    for event in stream_answer(question, offset, history, spend):
        if event["kind"] == "meta":
            reply.update(mode=event["mode"], sources=event["sources"])
        elif event["kind"] == "delta":
            reply["answer"] += event["text"]
        elif event["kind"] == "replace":
            reply.update(answer=event["text"], mode=event["mode"])
    reply["answer"] = reply["answer"].strip()
    return reply


def _note(text: str):
    """小谷自己的提示，不是答案。"""
    yield {"kind": "meta", "mode": "off", "sources": []}
    yield {"kind": "delta", "text": text}
    yield {"kind": "done"}


def stream_answer(question: str, offset: int = 0, history: list | None = None, spend=None):
    """AI 按字数收费，所以先用不花钱的办法：程序能直接回答的、以前答过的，都不调用 AI。

    spend 在真正调用 AI 之前执行，次数用完就抛出 RateLimited；它返回的函数用来退回这一次。"""
    history = history or []
    question = question.strip()
    off = _off_topic_reply(question)
    if off:
        yield from _note(off)
        return

    yield {"kind": "status", "text": "小谷正在 Wiki 里检索相关资料…"}
    packed = _retrieve(question, history)
    if not packed:
        yield from _note("Wiki 里没有检索到能回答这句的资料。换个作物、村民或地点名称再问。")
        return

    sources = packed.get("sources") or []
    ready = packed.get("answer")
    known = None if ready else answer_cache.find(question, packed["notes"], _CALC_SYSTEM)
    if ready or known:
        yield {"kind": "meta", "mode": "wiki" if ready else chat_model.provider(), "sources": sources}
        yield {"kind": "delta", "text": ready or known}
        yield {"kind": "done", "sources": sources}
        return

    problem = chat_model.unavailable()
    if problem:
        yield from _note(problem)
        return
    refund = None
    if spend:
        try:
            refund = spend()
        except RateLimited as error:
            yield from _note(error.message)
            return

    yield {"kind": "meta", "mode": chat_model.provider(), "sources": sources}
    yield {"kind": "status", "text": "小谷正在根据资料计算…"}
    result, pieces = _model_answer_stream(question, packed["notes"])
    for chunk in pieces:
        yield {"kind": "delta", "text": chunk}
    if result["ok"]:
        answer_cache.save(question, packed["notes"], _CALC_SYSTEM, result["text"])
        yield {"kind": "done", "sources": sources}
        return
    if result.get("bad") and chat_model.provider() == "cloud":
        # 只是夹带了资料外的数字或名称，按资料重写一次多半就对了。本机模型太慢，不重写。
        result, pieces = _model_answer_stream(question, packed["notes"], result["bad"])
        for _chunk in pieces:
            pass
        if result["ok"]:
            answer_cache.save(question, packed["notes"], _CALC_SYSTEM, result["text"])
            yield {"kind": "replace", "text": result["text"], "mode": chat_model.provider(), "sources": sources}
            yield {"kind": "done", "sources": sources}
            return
    if refund:  # 没给出答案，不算用掉本人的一次
        refund(billed=not result["error"])
    yield {
        "kind": "replace",
        "text": result["error"] or "小谷这次没有根据 Wiki 资料算出结果。请再问一次。",
        "mode": "off",
        "sources": [],
    }
    yield {"kind": "done"}
