"""频率限制。次数记在 app.db 里，重启网站或开多个进程都不会清零。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import time

from fastapi import Request

from .auth import session_secret
from .db import connect

MINUTE, HOUR, DAY = 60, 3600, 86400

# 每条规则是（最多次数，多少秒内）。
RULES: dict[str, tuple[tuple[int, int], ...]] = {
    "register_try_ip": ((10, HOUR),),
    "register_ok_ip": ((5, DAY),),
    "captcha_used": ((1, HOUR),),
    "captcha_ip": ((60, HOUR),),
    "mail_bind": ((1, MINUTE), (5, DAY)),
    "mail_reset": ((1, MINUTE), (5, DAY)),
    "mail_ip": ((10, HOUR), (30, DAY)),
    "login_user_ip": ((8, 15 * MINUTE),),
    "login_user": ((60, HOUR),),
    "login_ip": ((30, 15 * MINUTE),),
    "forgot_user": ((5, HOUR), (10, DAY)),
    "forgot_ip": ((10, HOUR),),
    "password": ((10, HOUR),),
    "post": ((5, 10 * MINUTE), (20, DAY)),
    "comment": ((10, MINUTE), (200, DAY)),
    "message": ((20, MINUTE), (300, DAY)),
    "stranger": ((10, DAY),),
    "report": ((20, DAY),),
    "ask_guest": ((5, MINUTE), (30, DAY)),
    "ask_user": ((10, MINUTE), (100, DAY)),
    "ask_ip": ((300, DAY),),
    "feedback": ((30, HOUR),),
}


class RateLimited(Exception):
    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))
        self.message = f"{message}请 {_wait_text(self.retry_after)}后再试。"


def _wait_text(seconds: int) -> str:
    if seconds < MINUTE:
        return f"{seconds} 秒"
    if seconds < HOUR:
        return f"{-(-seconds // MINUTE)} 分钟"
    return f"{-(-seconds // HOUR)} 小时"


def client_key(request: Request) -> str:
    """来访 IP 的指纹。只存指纹，不存 IP 原文。

    放在 nginx 后面时，要让它传 X-Forwarded-For，否则所有人会被算成同一个 IP。
    """
    host = request.client.host if request.client else ""
    try:
        address = ipaddress.ip_address(host)
        if address.version == 6:
            if address.ipv4_mapped:
                host = str(address.ipv4_mapped)
            else:
                # 一条宽带通常分到整段 /64，按整段算，换后缀绕不过去。
                host = str(ipaddress.ip_network(f"{host.split('%')[0]}/64", strict=False))
    except ValueError:
        pass
    return hmac.new(session_secret().encode(), host.encode(), hashlib.sha256).hexdigest()[:24]


def hit(scope: str, who: object, message: str, rules: tuple[tuple[int, int], ...] | None = None) -> None:
    """记一次操作；超过次数就抛出 RateLimited，被拒绝的不再累加。"""
    now = time.time()
    conn = connect()
    try:
        # 先拿写锁再数，同时涌进来的请求不会一起漏过去。
        conn.execute("BEGIN IMMEDIATE")
        _check(conn, scope, str(who), message, rules or RULES[scope], now)
        conn.execute("DELETE FROM rate_hits WHERE at < ?", (now - DAY,))
        conn.execute("INSERT INTO rate_hits(scope, who, at) VALUES (?, ?, ?)", (scope, str(who), now))
        conn.commit()
    finally:
        conn.close()


def check(scope: str, who: object, message: str, rules=None) -> None:
    """只看有没有超过次数，不记录。"""
    conn = connect()
    try:
        _check(conn, scope, str(who), message, rules or RULES[scope], time.time())
    finally:
        conn.close()


def _check(conn, scope: str, who: str, message: str, rules, now: float) -> None:
    for count, seconds in rules:
        # 倒数第 count 次还在时间窗里，就说明已经用满。
        row = conn.execute(
            """
            SELECT at FROM rate_hits WHERE scope=? AND who=? AND at > ?
            ORDER BY at DESC LIMIT 1 OFFSET ?
            """,
            (scope, who, now - seconds, count - 1),
        ).fetchone()
        if row:
            raise RateLimited(message, row["at"] + seconds - now + 1)


def forget(scope: str, who: object) -> None:
    conn = connect()
    conn.execute("DELETE FROM rate_hits WHERE scope=? AND who=?", (scope, str(who)))
    conn.commit()
    conn.close()


def limit_ask(request: Request, user) -> None:
    ip = client_key(request)
    if user:
        hit("ask_user", user["id"], "提问太频繁了，")
        hit("ask_ip", ip, "这个网络今天提问太多了，")
    else:
        hit("ask_guest", ip, "提问太频繁了，登录后次数更多，")
    try:
        total = int(os.getenv("ASK_DAILY_LIMIT", "2000"))
    except ValueError:
        total = 2000
    hit("ask_total", "all", "小谷今天回答的问题已经到上限了，", ((max(1, total), DAY),))
