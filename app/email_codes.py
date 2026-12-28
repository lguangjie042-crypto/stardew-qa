"""邮箱验证码：绑定邮箱和找回密码共用。"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time

from .auth import session_secret
from .db import connect

LIFETIME = 10 * 60
MAX_TRIES = 5
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,24}")


def clean_email(value: str) -> str:
    """返回统一成小写的邮箱；格式不对返回空。"""
    value = value.strip()
    return value.lower() if len(value) <= 254 and _EMAIL.fullmatch(value) else ""


def _hash(user_id: int, purpose: str, email: str, code: str) -> str:
    text = f"email-code:{user_id}:{purpose}:{email}:{code}"
    return hmac.new(session_secret().encode(), text.encode(), hashlib.sha256).hexdigest()


def create(user_id: int, purpose: str, email: str) -> str:
    """生成新的 6 位验证码，旧的随即作废。"""
    code = f"{secrets.randbelow(1_000_000):06d}"
    conn = connect()
    conn.execute("DELETE FROM email_codes WHERE expires < ?", (time.time(),))
    conn.execute(
        """
        INSERT INTO email_codes(user_id, purpose, email, code_hash, expires, tries) VALUES (?, ?, ?, ?, ?, 0)
        ON CONFLICT(user_id, purpose) DO UPDATE SET
            email=excluded.email, code_hash=excluded.code_hash, expires=excluded.expires, tries=0
        """,
        (user_id, purpose, email, _hash(user_id, purpose, email, code), time.time() + LIFETIME),
    )
    conn.commit()
    conn.close()
    return code


def drop(user_id: int, purpose: str) -> None:
    conn = connect()
    conn.execute("DELETE FROM email_codes WHERE user_id=? AND purpose=?", (user_id, purpose))
    conn.commit()
    conn.close()


def waiting_email(user_id: int, purpose: str) -> str:
    """正在等验证码的邮箱，没有就返回空。"""
    conn = connect()
    row = conn.execute(
        "SELECT email FROM email_codes WHERE user_id=? AND purpose=? AND expires > ? AND tries < ?",
        (user_id, purpose, time.time(), MAX_TRIES),
    ).fetchone()
    conn.close()
    return row["email"] if row else ""


def use(user_id: int, purpose: str, code: str) -> str:
    """验证码正确就作废它并返回邮箱，否则返回空。先记次数再比对，同时猜也算得准。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT email, code_hash FROM email_codes WHERE user_id=? AND purpose=? AND expires > ? AND tries < ?",
            (user_id, purpose, time.time(), MAX_TRIES),
        ).fetchone()
        if not row:
            return ""
        good = hmac.compare_digest(row["code_hash"], _hash(user_id, purpose, row["email"], code.strip()))
        if good:
            conn.execute("DELETE FROM email_codes WHERE user_id=? AND purpose=?", (user_id, purpose))
        else:
            conn.execute(
                "UPDATE email_codes SET tries=tries+1 WHERE user_id=? AND purpose=?", (user_id, purpose)
            )
        conn.commit()
        return row["email"] if good else ""
    finally:
        conn.close()


def bind(user_id: int, email: str) -> bool:
    """一个邮箱只能绑一个账号，已经被别人绑了就返回 False。"""
    conn = connect()
    try:
        conn.execute("UPDATE users SET email=? WHERE id=?", (email or None, user_id))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()
