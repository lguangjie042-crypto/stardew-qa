from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import unicodedata
from datetime import datetime, timezone

from fastapi import Request

from .db import connect
from .moderation import screen

AVATARS = [
    {"id": "farmer", "emoji": "👨‍🌾", "name": "农夫"},
    {"id": "cow", "emoji": "🐄", "name": "奶牛"},
    {"id": "chicken", "emoji": "🐔", "name": "鸡"},
    {"id": "pig", "emoji": "🐷", "name": "猪"},
    {"id": "goat", "emoji": "🐐", "name": "羊"},
    {"id": "duck", "emoji": "🦆", "name": "鸭"},
    {"id": "dino", "emoji": "🦖", "name": "恐龙"},
    {"id": "horse", "emoji": "🐴", "name": "马"},
    {"id": "fish", "emoji": "🐟", "name": "鱼"},
    {"id": "lobster", "emoji": "🦞", "name": "龙虾"},
    {"id": "gem", "emoji": "💎", "name": "宝石"},
    {"id": "star", "emoji": "⭐", "name": "星之果实"},
    {"id": "crop", "emoji": "🌾", "name": "麦穗"},
    {"id": "parsnip", "emoji": "🥕", "name": "防风草"},
    {"id": "strawberry", "emoji": "🍓", "name": "草莓"},
    {"id": "blueberry", "emoji": "🫐", "name": "蓝莓"},
    {"id": "grape", "emoji": "🍇", "name": "葡萄"},
    {"id": "pumpkin", "emoji": "🎃", "name": "南瓜"},
    {"id": "melon", "emoji": "🍈", "name": "甜瓜"},
    {"id": "sunflower", "emoji": "🌻", "name": "向日葵"},
    {"id": "flower", "emoji": "🌸", "name": "花舞"},
    {"id": "mushroom", "emoji": "🍄", "name": "蘑菇"},
    {"id": "honey", "emoji": "🍯", "name": "蜂蜜"},
    {"id": "beer", "emoji": "🍺", "name": "啤酒"},
    {"id": "coffee", "emoji": "☕", "name": "咖啡"},
    {"id": "egg", "emoji": "🥚", "name": "鸡蛋"},
    {"id": "cheese", "emoji": "🧀", "name": "奶酪"},
    {"id": "axe", "emoji": "🪓", "name": "斧头"},
    {"id": "pick", "emoji": "⛏️", "name": "镐"},
    {"id": "rod", "emoji": "🎣", "name": "鱼竿"},
    {"id": "sword", "emoji": "⚔️", "name": "剑"},
    {"id": "house", "emoji": "🏠", "name": "农舍"},
    {"id": "bus", "emoji": "🚌", "name": "巴士"},
    {"id": "wizard", "emoji": "🧙", "name": "法师"},
    {"id": "ring", "emoji": "💍", "name": "戒指"},
    {"id": "moon", "emoji": "🌙", "name": "月亮"},
    {"id": "junimo", "emoji": "🟢", "name": "祝尼魔"},
    {"id": "cat", "emoji": "🐱", "name": "猫"},
    {"id": "dog", "emoji": "🐶", "name": "狗"},
]


MIN_RECOVERY = 8
CLOSED_NAME = "已注销用户"
_BLANK_LETTERS = {"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"}


def session_secret() -> str:
    """登录状态的签名密钥。没设或太短就不启动，否则别人可以伪造任何人的登录。"""
    value = os.getenv("SESSION_SECRET", "").strip()
    if len(value) < 32:
        raise RuntimeError(
            "请先在 .env 里设置至少 32 位的随机 SESSION_SECRET。可以用这条命令生成："
            'python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    return value


def _name_error(username: str) -> str | None:
    if not (2 <= len(username) <= 16):
        return "用户名需要 2 到 16 个字符"
    if any(
        ch in _BLANK_LETTERS or (ch != " " and unicodedata.category(ch)[0] in "CZ") for ch in username
    ):
        return "用户名里不能有看不见的字符"
    if username.startswith("@") or username.isdigit():
        return "用户名不能以 @ 开头，也不能全是数字，免得和序号混淆"
    if CLOSED_NAME in username:
        return "这个用户名留给已注销的账号，请换一个"
    if screen(username)[0]:
        return "用户名里有不合适的词，请换一个"
    return None


def _recovery_error(recovery: str, *same: str) -> str | None:
    if len(recovery) < MIN_RECOVERY:
        return f"安全口令至少 {MIN_RECOVERY} 位，用来找回密码"
    if len(set(recovery)) < 3 or recovery in same:
        return "安全口令太容易猜，不能和用户名、密码相同，也不能只用一两个字符重复"
    return None


def user_handle(user_id: int | None) -> str:
    if not user_id:
        return ""
    return f"@{int(user_id):04d}"


def avatar_emoji(avatar_id: str | None) -> str:
    for item in AVATARS:
        if item["id"] == avatar_id:
            return item["emoji"]
    return "👨‍🌾"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), 120000)
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hexhash = stored.split("$", 1)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), 120000)
    return hmac.compare_digest(digest.hex(), hexhash)


def is_admin(user) -> bool:
    return bool(user) and (user["role"] or "") == "admin"


def get_user_by_id(user_id: int):
    conn = connect()
    row = conn.execute(
        """
        SELECT id, username, created_at, avatar, recovery_hash, recovery_ok, role, muted_until,
               email, login_version, password_hash='' AS closed,
               COALESCE(disabled, 0) AS disabled
        FROM users WHERE id=?
        """,
        (user_id,),
    ).fetchone()
    conn.close()
    return row


def get_user_by_name(username: str):
    conn = connect()
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    conn.close()
    return row


def current_user(request: Request):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    user = get_user_by_id(int(user_id))
    stale = user and int(request.session.get("v", 0)) != user["login_version"]
    if not user or stale or int(user["disabled"] or 0):
        request.session.pop("user_id", None)
        return None
    return user


def start_session(request: Request, user_id: int) -> None:
    request.session["user_id"] = user_id
    request.session["v"] = get_user_by_id(user_id)["login_version"]


def password_matches(user_id: int, password: str) -> bool:
    conn = connect()
    row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    return bool(row) and verify_password(password, row["password_hash"])


def store_password(conn, user_id: int, password: str) -> None:
    """换密码，并让这个账号在所有设备上的登录失效。"""
    conn.execute(
        "UPDATE users SET password_hash=?, login_version=login_version+1 WHERE id=?",
        (hash_password(password), user_id),
    )


def register_user(username: str, password: str, recovery: str = "") -> tuple[dict | None, str | None]:
    username = username.strip()
    recovery = recovery.strip()
    error = _name_error(username)
    if error:
        return None, error
    if len(password) < 6:
        return None, "密码至少 6 位"
    error = _recovery_error(recovery, username, password)
    if error:
        return None, error
    if get_user_by_name(username):
        return None, "这个用户名已经被占用"
    conn = connect()
    conn.execute(
        """
        INSERT INTO users(username, password_hash, created_at, avatar, recovery_hash, recovery_ok, role, disabled)
        VALUES (?, ?, ?, ?, ?, 1, 'user', 0)
        """,
        (
            username,
            hash_password(password),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "farmer",
            hash_password(recovery),
        ),
    )
    conn.commit()
    user_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return {"id": user_id, "username": username}, None


def get_user_by_handle(handle: str):
    raw = handle.strip().lstrip("@")
    if not raw.isdigit():
        return None
    return get_user_by_id(int(raw))


def get_user_by_email(email: str):
    conn = connect()
    row = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    conn.close()
    return get_user_by_id(row["id"]) if row else None


def find_account(username: str):
    name = username.strip()
    return get_user_by_name(name) or get_user_by_handle(name)


def login_user(username: str, password: str):
    user = find_account(username)
    # 用序号找到的记录不带密码，再按用户名取完整记录。
    if user:
        user = get_user_by_name(user["username"])
    if not user or not verify_password(password, user["password_hash"]):
        return None
    return user


def change_username(user_id: int, new_name: str) -> str | None:
    new_name = new_name.strip()
    error = _name_error(new_name)
    if error:
        return error
    existing = get_user_by_name(new_name)
    if existing and existing["id"] != user_id:
        return "这个用户名已经被占用"
    conn = connect()
    old = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
    old_name = old["username"] if old else ""
    conn.execute("UPDATE users SET username=? WHERE id=?", (new_name, user_id))
    conn.execute("UPDATE posts SET nickname=? WHERE user_id=?", (new_name, user_id))
    conn.execute(
        "UPDATE comments SET nickname=? WHERE user_id=? AND nickname=?",
        (new_name, user_id, old_name),
    )
    conn.commit()
    conn.close()
    return None


def set_avatar(user_id: int, avatar_id: str) -> bool:
    if avatar_id not in {item["id"] for item in AVATARS}:
        return False
    conn = connect()
    conn.execute("UPDATE users SET avatar=? WHERE id=?", (avatar_id, user_id))
    conn.commit()
    conn.close()
    return True


def change_password(user_id: int, old_password: str, new_password: str) -> str | None:
    conn = connect()
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        conn.close()
        return "账号不存在"
    if not verify_password(old_password, row["password_hash"]):
        conn.close()
        return "当前密码不对"
    if len(new_password) < 6:
        conn.close()
        return "新密码至少 6 位"
    store_password(conn, user_id, new_password)
    conn.commit()
    conn.close()
    return None


def close_account(user_id: int, password: str) -> str | None:
    """注销账号：删掉个人信息，帖子、评论和私信留下，名字换成「已注销用户」。

    这一行用户记录要留着，别人的回复和私信都指着它。密码清空就表示已注销，再也登录不了。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT username, password_hash, role FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return "当前密码不对"
        if is_admin(row):
            return "管理员账号不能注销，免得网站没人管理"
        name = f"{CLOSED_NAME}{user_id:04d}"
        conn.execute(
            """
            UPDATE users SET username=?, password_hash='', recovery_hash=NULL, recovery_ok=0, email=NULL,
                   avatar='farmer', muted_until='', disabled=1, login_version=login_version+1
            WHERE id=?
            """,
            (name, user_id),
        )
        conn.execute("UPDATE posts SET nickname=? WHERE user_id=?", (name, user_id))
        conn.execute("UPDATE comments SET nickname=? WHERE user_id=?", (name, user_id))
        # 有些旧评论把「回复 @名字：」直接写在正文开头。
        for colon in "：:":
            old = f"回复 @{row['username']}{colon}"
            conn.execute(
                "UPDATE comments SET body=? || substr(body, ?) WHERE substr(body, 1, ?)=?",
                (f"回复 @{name}{colon}", len(old) + 1, len(old), old),
            )
        # 别人拉黑这个账号的记录留着，不然以前的评论又会冒出来提醒对方。
        for table in ("post_likes", "post_saves", "blocks", "email_codes", "notice_reads", "like_reads", "admin_notices"):
            conn.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        conn.commit()
    finally:
        conn.close()  # 没提交的改动会自动撤回
    return None


def set_recovery(user_id: int, recovery: str) -> str | None:
    recovery = recovery.strip()
    conn = connect()
    row = conn.execute("SELECT username, password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    error = _recovery_error(recovery, row["username"])
    if not error and verify_password(recovery, row["password_hash"]):
        error = "安全口令不能和密码相同"
    if error:
        conn.close()
        return error
    conn.execute("UPDATE users SET recovery_hash=?, recovery_ok=1 WHERE id=?", (hash_password(recovery), user_id))
    conn.commit()
    conn.close()
    return None


def reset_password(username: str, recovery: str, new_password: str) -> str | None:
    user = get_user_by_name(username.strip())
    if not user or not user["recovery_hash"]:
        return "找不到这个账号，或还没设置安全口令"
    if not verify_password(recovery.strip(), user["recovery_hash"]):
        return "安全口令不对"
    if len(new_password) < 6:
        return "新密码至少 6 位"
    conn = connect()
    store_password(conn, user["id"], new_password)
    conn.commit()
    conn.close()
    return None
