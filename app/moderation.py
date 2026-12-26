"""社区管理规则：敏感词、拉黑、陌生人私信和禁言。"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from .db import ROOT

WORDS_FILE = ROOT / "data" / "sensitive_words.txt"
FOREVER = "9999-12-31T00:00:00+00:00"
MUTE_CHOICES = {"1": "1 天", "7": "7 天", "forever": "永久"}
REPORT_REASONS = ("辱骂攻击", "骚扰", "色情低俗", "广告或诈骗", "其他")

_words: dict[str, list[str]] = {"拦截": [], "审核": []}
_words_stamp: tuple[int, int] | None = None


class Refused(Exception):
    """不允许发布。text 是用户写好的内容，要还给用户，免得白写。"""

    def __init__(self, message: str, text: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.text = text


def _plain(text: str) -> str:
    """全角转半角、转小写，去掉零宽字符。"""
    text = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _load_words() -> dict[str, list[str]]:
    global _words, _words_stamp
    try:
        info = WORDS_FILE.stat()
    except OSError:
        return _words
    stamp = (info.st_mtime_ns, info.st_size)
    if stamp == _words_stamp:
        return _words
    found: dict[str, list[str]] = {"拦截": [], "审核": []}
    section = "审核"
    raw = WORDS_FILE.read_bytes()
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("gb18030", errors="ignore")  # 用旧版记事本存过的文件
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1] if line[1:-1] in found else "审核"
            continue
        found[section].append(_plain(line))
    _words, _words_stamp = found, stamp
    return found


def _contains(text: str, word: str) -> bool:
    if word.isascii():
        # 英文缩写要独立出现才算，「sb」不能误伤「usb」。
        return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None
    return word in text


def screen(text: str) -> tuple[str, str]:
    """返回（结论, 命中的词）。结论是「拦截」「审核」或空。"""
    words = _load_words()
    plain = _plain(text)
    for level in ("拦截", "审核"):
        for word in words[level]:
            if _contains(plain, word):
                return level, word
    # 去掉符号后才拼成的词可能是巧合（「真傻，逼我……」），只送审核，不直接拦。
    squeezed = re.sub(r"[\W_]+", "", plain)
    for word in (*words["拦截"], *words["审核"]):
        if not word.isascii() and word in squeezed:
            return "审核", word
    return "", ""


def refuse_blocked_words(text: str) -> bool:
    """有违规词就拒绝；返回 True 表示要先审核。"""
    level, word = screen(text)
    if level == "拦截":
        raise Refused(f"内容里有不允许的词「{word}」，改掉后再发。", text)
    return level == "审核"


# ---- 禁言 ----


def mute_end(days: str) -> str:
    if days == "forever":
        return FOREVER
    end = datetime.now(timezone.utc) + timedelta(days=int(days))
    return end.isoformat(timespec="seconds")


def muted_text(user) -> str:
    """还在禁言就返回说明，否则返回空。"""
    until = (user["muted_until"] or "") if user else ""
    if not until or until <= datetime.now(timezone.utc).isoformat(timespec="seconds"):
        return ""
    if until == FOREVER:
        return "你已被永久禁言，可以浏览，但不能发帖、评论和私信。"
    local = datetime.fromisoformat(until).astimezone(timezone(timedelta(hours=8)))
    return f"你被禁言到 {local:%Y-%m-%d %H:%M}（北京时间），期间不能发帖、评论和私信。"


def refuse_muted(user, text: str = "") -> None:
    message = muted_text(user)
    if message:
        raise Refused(message, text)


# ---- 私信 ----


def has_blocked(conn, user_id: int, other_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM blocks WHERE user_id=? AND blocked_id=?", (user_id, other_id)
    ).fetchone()
    return row is not None


def chat_state(conn, sender, recipient_id: int) -> tuple[str, bool]:
    """返回（不能发的原因, 这是不是第一次找陌生人）。"""
    if conn.execute("SELECT 1 FROM users WHERE id=? AND password_hash=''", (recipient_id,)).fetchone():
        return "对方已注销账号，不能再发私信。", False
    if has_blocked(conn, sender["id"], recipient_id):
        return "你已拉黑对方。解除拉黑后才能发私信。", False
    if has_blocked(conn, recipient_id, sender["id"]):
        return "对方暂时不接收你的私信。", False
    replied = conn.execute(
        "SELECT 1 FROM messages WHERE sender_id=? AND recipient_id=? LIMIT 1",
        (recipient_id, sender["id"]),
    ).fetchone()
    if replied or (sender["role"] or "") == "admin":
        return "", False
    sent = conn.execute(
        "SELECT 1 FROM messages WHERE sender_id=? AND recipient_id=? LIMIT 1",
        (sender["id"], recipient_id),
    ).fetchone()
    if sent:
        return "对方回复之前只能发 1 条私信，请等对方回复。", False
    return "", True


def refuse_chat(conn, sender, recipient_id: int, text: str = "") -> bool:
    """不能发就拒绝；返回 True 表示这是第一次找陌生人。"""
    reason, stranger = chat_state(conn, sender, recipient_id)
    if reason:
        raise Refused(reason, text)
    return stranger


# ---- 举报和审核 ----

KIND_NAMES = {"post": "帖子", "comment": "评论", "message": "私信"}
_TARGET_SQL = {
    "post": "SELECT id, user_id, id AS post_id, title || char(10) || body AS body FROM posts"
    " WHERE id=? AND pending=0",
    "comment": "SELECT c.id, c.user_id, c.post_id, c.body FROM comments c JOIN posts p ON p.id=c.post_id"
    " WHERE c.id=? AND c.pending=0 AND p.pending=0",
    "message": "SELECT id, sender_id AS user_id, post_id, body FROM messages WHERE id=? AND recipient_id=?",
}


def report_target(conn, kind: str, target_id: int, reporter_id: int):
    """能举报就返回内容。私信只有收到的人能举报，自己的内容不能举报。"""
    if kind not in _TARGET_SQL:
        return None
    args = (target_id, reporter_id) if kind == "message" else (target_id,)
    row = conn.execute(_TARGET_SQL[kind], args).fetchone()
    if not row or row["user_id"] == reporter_id:
        return None
    return row


def open_reports(conn) -> list[dict]:
    """还没处理的举报，同一条内容合在一起。"""
    rows = conn.execute(
        """
        SELECT r.*, a.username AS reporter, t.username AS target_name, COALESCE(t.role, '') AS target_role
        FROM reports r
        JOIN users a ON a.id = r.reporter_id
        LEFT JOIN users t ON t.id = r.target_user_id
        WHERE r.handled_at IS NULL
        ORDER BY r.id
        """
    ).fetchall()
    groups: dict[tuple[str, int], dict] = {}
    for row in rows:
        key = (row["kind"], row["target_id"])
        item = groups.setdefault(key, {**dict(row), "reports": []})
        item["reports"].append(row)
    tables = {"post": "posts", "comment": "comments", "message": "messages"}
    for (kind, target_id), item in groups.items():
        found = conn.execute(f"SELECT 1 FROM {tables[kind]} WHERE id=?", (target_id,)).fetchone()
        item["gone"] = found is None
    return list(groups.values())


def pending_items(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT 'post' AS kind, p.id, p.id AS post_id, p.user_id, p.title || char(10) || p.body AS body,
               p.created_at, COALESCE(u.username, p.nickname) AS name
        FROM posts p LEFT JOIN users u ON u.id = p.user_id WHERE p.pending=1
        UNION ALL
        SELECT 'comment', c.id, c.post_id, c.user_id, c.body, c.created_at, COALESCE(u.username, c.nickname)
        FROM comments c LEFT JOIN users u ON u.id = c.user_id WHERE c.pending=1
        ORDER BY 6
        """
    ).fetchall()
    return [{**dict(row), "word": screen(row["body"])[1]} for row in rows]


def tell(conn, user_id: int | None, line: str, title: str = "") -> None:
    """把审核和举报的结果放进这个人的「消息」。不写是谁举报的，也不写别人的私信内容。"""
    if user_id:
        conn.execute(
            """
            INSERT INTO admin_notices(user_id, line, title, created_at)
            SELECT id, ?, ?, ? FROM users WHERE id=? AND password_hash!=''
            """,
            (line, title, datetime.now(timezone.utc).isoformat(timespec="seconds"), user_id),
        )


def todo_count(conn) -> int:
    return conn.execute(
        """
        SELECT (SELECT COUNT(*) FROM posts WHERE pending=1)
             + (SELECT COUNT(*) FROM comments WHERE pending=1)
             + (SELECT COUNT(*) FROM (SELECT DISTINCT kind, target_id FROM reports WHERE handled_at IS NULL))
        """
    ).fetchone()[0]
