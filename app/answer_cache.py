"""存下 AI 答过的题，相同问题直接用，不再花钱问一遍。

只存问题的指纹和答案，不存问题原文，也不记是谁问的。指纹里包含当时用的 Wiki 资料、
提示词和模型，任何一样变了，旧答案就对不上，会重新问 AI。
"""

from __future__ import annotations

import hashlib
import re
import time

from . import chat_model
from .db import connect

KEEP_DAYS = 90


def _plain(question: str) -> str:
    """「有多少种水果？」和「有多少种水果」算同一个问题。"""
    return re.sub(r"[\s\W_]+", "", question).lower()


def _mark(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _key(question: str, notes: str, prompt: str) -> str:
    model = chat_model.cloud_model() if chat_model.provider() == "cloud" else "ollama"
    return _mark(_plain(question), notes, prompt, model)


def find(question: str, notes: str, prompt: str) -> str:
    conn = connect()
    row = conn.execute(
        "SELECT answer FROM ask_cache WHERE key=? AND at > ?",
        (_key(question, notes, prompt), time.time() - KEEP_DAYS * 86400),
    ).fetchone()
    conn.close()
    return row["answer"] if row else ""


def save(question: str, notes: str, prompt: str, answer: str) -> None:
    now = time.time()
    conn = connect()
    conn.execute("DELETE FROM ask_cache WHERE at < ?", (now - KEEP_DAYS * 86400,))
    conn.execute(
        "INSERT OR REPLACE INTO ask_cache(key, question, answer, at) VALUES (?, ?, ?, ?)",
        (_key(question, notes, prompt), _mark(_plain(question)), answer, now),
    )
    conn.commit()
    conn.close()


def forget(question: str) -> None:
    """有人点了「没帮助」，这题下次重新问 AI。"""
    conn = connect()
    conn.execute("DELETE FROM ask_cache WHERE question=?", (_mark(_plain(question)),))
    conn.commit()
    conn.close()
