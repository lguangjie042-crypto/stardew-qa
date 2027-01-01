from __future__ import annotations

import json
import mimetypes
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from .ai import answer_question, stream_answer, _prefer_ollama
from markupsafe import Markup, escape

from .auth import (
    AVATARS,
    avatar_emoji,
    change_password,
    change_username,
    close_account,
    current_user,
    find_account,
    get_user_by_email,
    get_user_by_handle,
    is_admin,
    login_user,
    password_matches,
    register_user,
    reset_password,
    session_secret,
    set_avatar,
    set_recovery,
    start_session,
    store_password,
    user_handle,
)
from .db import connect, db_file, init_db
from . import answer_cache, captcha, chat_model, email_codes, limits, mailer, moderation, wiki_sync
from .limits import RateLimited
from .moderation import Refused
from .catalog import CATEGORY_ORDER, SECTIONS
from .rag import (
    chat_model_name,
    embed_model_name,
    index_is_current,
    ollama_model_names,
    _model_ready,
)
from .wiki import (
    count_pages,
    get_page,
    get_page_by_title,
    last_sync,
    list_pages,
    recategorize_all,
    wiki_count,
)

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR.parent / ".env")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
def mentionize(text: str) -> Markup:
    safe = str(escape(text or ""))
    linked = re.sub(
        r"@(\d{1,6})",
        lambda m: f'<a class="handle" href="/u/{int(m.group(1)):04d}">@{int(m.group(1)):04d}</a>',
        safe,
    )
    return Markup(linked.replace("\n", "<br>"))


templates.env.globals["avatar_emoji"] = avatar_emoji
templates.env.globals["AVATARS"] = AVATARS
templates.env.globals["user_handle"] = user_handle
templates.env.globals["mentionize"] = mentionize
templates.env.globals["captcha_token"] = captcha.new_token
templates.env.globals["mail_on"] = mailer.enabled
templates.env.globals["KIND_NAMES"] = moderation.KIND_NAMES
templates.env.globals["MUTE_CHOICES"] = moderation.MUTE_CHOICES
templates.env.globals["REPORT_REASONS"] = moderation.REPORT_REASONS


def site_setting(name: str) -> str:
    return os.getenv(name, "").strip()


templates.env.globals["site_setting"] = site_setting


def forum_when(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(timezone(timedelta(hours=8)))
    clock = f"{local.hour:02d}:{local.minute:02d}"
    if local.year == datetime.now(timezone(timedelta(hours=8))).year:
        return f"{local.month}月{local.day}日 {clock}"
    return f"{local.year}年{local.month}月{local.day}日 {clock}"


def excerpt(value: str, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


templates.env.filters["forum_when"] = forum_when
templates.env.filters["excerpt"] = excerpt

# 不公开自动生成的接口文档页。
app = FastAPI(title="星露谷问答社", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(),
    same_site="lax",
    https_only=site_setting("SITE_HTTPS") == "1",
)
mimetypes.add_type("image/webp", ".webp")  # Ubuntu 自带的 Python 不认识 webp
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")


@app.on_event("startup")
def startup() -> None:
    init_db()
    recategorize_all()

    def _warm() -> None:
        try:
            from .rag import warm_index

            warm_index()
        except Exception:
            pass

    # 云端模型不用 Ollama，也就不用准备向量库。
    if chat_model.provider() == "cloud":
        return
    import threading

    threading.Thread(target=_warm, daemon=True).start()


def ctx(request: Request, **extra):
    user = current_user(request)
    data = {
        "request": request,
        "wiki_count": wiki_count(),
        "last_sync": last_sync(),
        "user": user,
        "is_admin": is_admin(user),
        "muted": moderation.muted_text(user),
        "categories": CATEGORY_ORDER,
        "path": request.url.path,
    }
    data.update(extra)
    return data


@app.exception_handler(RateLimited)
def rate_limited(request: Request, error: RateLimited):
    headers = {"Retry-After": str(error.retry_after)}
    if request.url.path.startswith("/api/") or wants_stay(request):
        return JSONResponse({"ok": False, "detail": error.message}, status_code=429, headers=headers)
    return templates.TemplateResponse(
        request, "limited.html", ctx(request, message=error.message), status_code=429, headers=headers
    )


@app.exception_handler(Refused)
def refused(request: Request, error: Refused):
    if wants_stay(request):
        return JSONResponse({"ok": False, "detail": error.message}, status_code=403)
    return templates.TemplateResponse(
        request, "refused.html", ctx(request, message=error.message, text=error.text), status_code=403
    )


def require_admin(request: Request, next_url: str):
    user = current_user(request)
    if not user:
        return None, RedirectResponse(f"/me?next={quote(next_url)}", status_code=303)
    if not is_admin(user):
        return None, RedirectResponse("/me", status_code=303)
    return user, None


def login_required(request: Request, next_url: str):
    if current_user(request):
        return None
    return RedirectResponse(f"/me?next={quote(next_url)}", status_code=303)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_next(url: str, fallback: str) -> str:
    # 浏览器会把反斜杠当斜杠、忽略换行和制表符，「/\evil.com」也会跳到站外。
    if not url.startswith("/") or url.startswith("//") or "\\" in url:
        return fallback
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return fallback
    return url


def wants_stay(request: Request) -> bool:
    return request.headers.get("x-stay") == "1"


def owns(user, owner_id) -> bool:
    if not user or owner_id is None:
        return False
    return int(owner_id) == int(user["id"])


def cabinet(user_id: int):
    conn = connect()
    posts = conn.execute(
        "SELECT id, title, created_at, pending FROM posts WHERE user_id=? ORDER BY id DESC",
        (user_id,),
    ).fetchall()
    favorites = conn.execute(
        """
        SELECT p.id, p.title, p.created_at
        FROM post_saves s
        JOIN posts p ON p.id = s.post_id
        WHERE s.user_id=?
        ORDER BY s.created_at DESC, p.id DESC
        """,
        (user_id,),
    ).fetchall()
    conn.close()
    return posts, favorites


def chat_peers(conn, user_id: int):
    return conn.execute(
        """
        SELECT u.id, u.username, COALESCE(u.avatar, 'farmer') AS avatar
        FROM users u
        WHERE u.password_hash!='' AND u.id IN (
            SELECT CASE WHEN sender_id = ? THEN recipient_id ELSE sender_id END
            FROM messages
            WHERE sender_id = ? OR recipient_id = ?
        )
        ORDER BY u.username
        """,
        (user_id, user_id, user_id),
    ).fetchall()


def comment_root_id(conn, comment_id: int) -> int:
    seen = set()
    current = comment_id
    while current and current not in seen:
        seen.add(current)
        row = conn.execute("SELECT id, parent_id FROM comments WHERE id=?", (current,)).fetchone()
        if not row or not row["parent_id"]:
            return int(row["id"]) if row else comment_id
        current = int(row["parent_id"])
    return comment_id


def comment_forest(rows):
    nodes = {}
    for row in rows:
        item = dict(row)
        item["children"] = []
        item["reply_count"] = 0
        item["reply_to"] = ""
        nodes[item["id"]] = item
    roots = []
    for item in nodes.values():
        parent_id = item.get("parent_id")
        parent = nodes.get(parent_id) if parent_id else None
        if parent:
            item["reply_to"] = parent["nickname"]
            parent["children"].append(item)
        else:
            roots.append(item)

    def count(node):
        total = 0
        for child in node["children"]:
            total += 1 + count(child)
        node["reply_count"] = total
        return total

    for root in roots:
        count(root)
    return roots


REPLY_MARK = re.compile(r"^回复\s*@(.+?)[：:]\s*(.+)$", re.S)


@app.get("/")
def home(request: Request):
    return templates.TemplateResponse("landing.html", ctx(request))


@app.get("/wiki")
def wiki_index(request: Request, q: str = "", cat: str = "", p: int = 1, sync: str = ""):
    page_no = p if p > 0 else 1
    page_size = 60
    pages = []
    total = 0
    if q:
        total = count_pages(q=q, category=cat or None)
        pages = list_pages(
            q=q,
            category=cat or None,
            limit=page_size,
            offset=(page_no - 1) * page_size,
        )
    return templates.TemplateResponse(
        "index.html",
        ctx(
            request,
            ai_per_person=limits.ai_per_person(),
            sections=SECTIONS,
            pages=pages,
            q=q,
            cat=cat,
            p=page_no,
            total=total,
            page_size=page_size,
            sync_state=wiki_sync.state(),
            sync_error="只有管理员可以同步官方 Wiki" if sync == "forbidden" else "",
        ),
    )


@app.get("/wiki/go/{title:path}")
def wiki_go(request: Request, title: str):
    page = get_page_by_title(title)
    if not page:
        return templates.TemplateResponse(
            "wiki_missing.html",
            ctx(request, title=title),
            status_code=404,
        )
    return RedirectResponse(f"/wiki/{page['pageid']}", status_code=302)


@app.get("/wiki/{pageid}")
def wiki_detail(request: Request, pageid: int):
    page = get_page(pageid)
    if not page:
        raise HTTPException(404, "没有这条 Wiki 资料")
    return templates.TemplateResponse("wiki_detail.html", ctx(request, page=page))


@app.post("/wiki/sync")
def start_wiki_sync(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/me?next=/wiki", status_code=303)
    if not is_admin(user):
        return RedirectResponse("/wiki?sync=forbidden", status_code=303)
    wiki_sync.start()
    return RedirectResponse("/wiki#wiki-sync", status_code=303)


@app.get("/api/wiki/sync")
def wiki_sync_state(request: Request):
    if not is_admin(current_user(request)):
        raise HTTPException(403, "只有管理员可以查看")
    return wiki_sync.state()


def forum_posts(conn, viewer_id: int | None, date: str, author: str, content: str):
    params: list = []
    liked = "0 AS liked, 0 AS saved"
    if viewer_id:
        liked = (
            "EXISTS(SELECT 1 FROM post_likes l WHERE l.post_id=p.id AND l.user_id=?) AS liked, "
            "EXISTS(SELECT 1 FROM post_saves s WHERE s.post_id=p.id AND s.user_id=?) AS saved"
        )
        params.extend([viewer_id, viewer_id])
    sql = f"""
        SELECT p.id, p.nickname, p.title, p.body, p.created_at, p.user_id, p.pending,
               COALESCE(u.username, p.nickname) AS username,
               COALESCE(u.avatar, 'farmer') AS avatar,
               (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id AND c.pending=0) AS comments,
               {liked}
        FROM posts p
        LEFT JOIN users u ON u.id = p.user_id
        WHERE (p.pending=0 OR p.user_id=?)
    """
    params.append(viewer_id or 0)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        sql += " AND substr(p.created_at, 1, 10) = ?"
        params.append(date)
    else:
        date = ""
    author = (author or "").strip()[:32]
    if author:
        sql += " AND (COALESCE(u.username, p.nickname) LIKE ? OR p.nickname LIKE ?)"
        like = f"%{author}%"
        params.extend([like, like])
    content = (content or "").strip()[:80]
    if content:
        sql += " AND (p.title LIKE ? OR p.body LIKE ?)"
        like = f"%{content}%"
        params.extend([like, like])
    sql += " ORDER BY p.id DESC"
    return conn.execute(sql, params).fetchall(), date, author, content


@app.get("/forum")
def forum(request: Request, date: str = "", author: str = "", content: str = "", shared: str = ""):
    user = current_user(request)
    conn = connect()
    posts, date, author, content = forum_posts(conn, user["id"] if user else None, date, author, content)
    peers = chat_peers(conn, user["id"]) if user else []
    conn.close()
    query = []
    if date:
        query.append(f"date={quote(date)}")
    if author:
        query.append(f"author={quote(author)}")
    if content:
        query.append(f"content={quote(content)}")
    next_url = "/forum" + (f"?{'&'.join(query)}" if query else "")
    notice = "已分享到私聊" if shared else ""
    return templates.TemplateResponse(
        "forum.html",
        ctx(
            request,
            posts=posts,
            peers=peers,
            date=date,
            author=author,
            content=content,
            next_url=next_url,
            notice=notice,
        ),
    )


@app.get("/forum/new")
def forum_new(request: Request):
    redirect = login_required(request, "/forum/new")
    if redirect:
        return redirect
    return templates.TemplateResponse("forum_new.html", ctx(request))


@app.post("/forum/new")
def forum_create(request: Request, title: str = Form(...), body: str = Form(...)):
    redirect = login_required(request, "/forum/new")
    if redirect:
        return redirect
    user = current_user(request)
    title = title.strip()[:80]
    body = body.strip()[:4000]
    if not title or not body:
        return RedirectResponse("/forum/new", status_code=303)
    text = f"{title}\n{body}"
    moderation.refuse_muted(user, text)
    pending = moderation.refuse_blocked_words(text)
    limits.hit("post", user["id"], "发帖太频繁了，")
    conn = connect()
    conn.execute(
        "INSERT INTO posts(user_id, nickname, title, body, created_at, pending) VALUES (?, ?, ?, ?, ?, ?)",
        (user["id"], user["username"], title, body, now_iso(), int(pending)),
    )
    conn.commit()
    post_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return RedirectResponse(f"/forum/{post_id}", status_code=303)


def visible_post(conn, post_id: int, user):
    """帖子不存在，或还在审核又不是作者和管理员，都当作没有。出错时会关掉 conn。"""
    row = conn.execute("SELECT id, title, user_id, pending FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row or (row["pending"] and not is_admin(user) and not owns(user, row["user_id"])):
        conn.close()
        raise HTTPException(404, "帖子不存在")
    return row


def load_post(conn, post_id: int, viewer_id: int | None):
    liked = "0 AS liked, 0 AS saved"
    params: list = []
    if viewer_id:
        liked = (
            "EXISTS(SELECT 1 FROM post_likes l WHERE l.post_id=p.id AND l.user_id=?) AS liked, "
            "EXISTS(SELECT 1 FROM post_saves s WHERE s.post_id=p.id AND s.user_id=?) AS saved"
        )
        params.extend([viewer_id, viewer_id])
    params.append(post_id)
    return conn.execute(
        f"""
        SELECT p.*, COALESCE(u.username, p.nickname) AS username,
               COALESCE(u.avatar, 'farmer') AS avatar,
               {liked}
        FROM posts p
        LEFT JOIN users u ON u.id = p.user_id
        WHERE p.id=?
        """,
        params,
    ).fetchone()


@app.get("/forum/{post_id}")
def forum_post(request: Request, post_id: int, thread: int = 0, shared: str = "", back: str = ""):
    user = current_user(request)
    conn = connect()
    visible_post(conn, post_id, user)
    post = load_post(conn, post_id, user["id"] if user else None)
    back_url = back if back.startswith("/") and not back.startswith("//") else ""
    comments = conn.execute(
        """
        SELECT c.*, COALESCE(u.username, c.nickname) AS username,
               COALESCE(u.avatar, 'farmer') AS avatar
        FROM comments c
        LEFT JOIN users u ON u.id = c.user_id
        WHERE c.post_id=? AND (c.pending=0 OR c.user_id=? OR ?)
        ORDER BY c.id
        """,
        (post_id, user["id"] if user else 0, int(is_admin(user))),
    ).fetchall()
    peers = chat_peers(conn, user["id"]) if user else []
    conn.close()
    return templates.TemplateResponse(
        "post.html",
        ctx(
            request,
            post=post,
            roots=comment_forest(comments),
            peers=peers,
            next_url=f"/forum/{post_id}" + (f"?back={quote(back_url, safe='')}" if back_url else ""),
            back=back_url,
            open_thread=thread,
            notice="已分享到私聊" if shared else "",
        ),
    )


@app.post("/forum/{post_id}/like")
def toggle_like(request: Request, post_id: int, next: str = Form("/forum")):
    redirect = login_required(request, f"/forum/{post_id}")
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    visible_post(conn, post_id, user)
    existing = conn.execute(
        "SELECT 1 FROM post_likes WHERE user_id=? AND post_id=?",
        (user["id"], post_id),
    ).fetchone()
    if existing:
        conn.execute("DELETE FROM post_likes WHERE user_id=? AND post_id=?", (user["id"], post_id))
    else:
        conn.execute(
            "INSERT INTO post_likes(user_id, post_id, created_at) VALUES (?, ?, ?)",
            (user["id"], post_id, now_iso()),
        )
    conn.commit()
    conn.close()
    return RedirectResponse(safe_next(next, "/forum"), status_code=303)


@app.post("/forum/{post_id}/save")
def toggle_save(request: Request, post_id: int, next: str = Form("/forum")):
    redirect = login_required(request, f"/forum/{post_id}")
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    visible_post(conn, post_id, user)
    existing = conn.execute(
        "SELECT 1 FROM post_saves WHERE user_id=? AND post_id=?",
        (user["id"], post_id),
    ).fetchone()
    if existing:
        conn.execute("DELETE FROM post_saves WHERE user_id=? AND post_id=?", (user["id"], post_id))
    else:
        conn.execute(
            "INSERT INTO post_saves(user_id, post_id, created_at) VALUES (?, ?, ?)",
            (user["id"], post_id, now_iso()),
        )
    conn.commit()
    conn.close()
    return RedirectResponse(safe_next(next, "/forum"), status_code=303)


@app.post("/forum/{post_id}/share")
def share_post(request: Request, post_id: int, to: int = Form(...), next: str = Form("/forum")):
    stay = wants_stay(request)
    user = current_user(request)
    if not user:
        if stay:
            return JSONResponse({"ok": False}, status_code=401)
        return RedirectResponse(f"/me?next=/forum/{post_id}", status_code=303)
    if to == user["id"]:
        if stay:
            return JSONResponse({"ok": False})
        return RedirectResponse(safe_next(next, "/forum"), status_code=303)
    conn = connect()
    post = visible_post(conn, post_id, user)
    peer = conn.execute("SELECT id FROM users WHERE id=?", (to,)).fetchone()
    talked = conn.execute(
        """
        SELECT 1 FROM messages
        WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)
        """,
        (user["id"], to, to, user["id"]),
    ).fetchone()
    conn.close()
    sent = bool(peer and talked)
    if sent:
        if post["pending"]:
            raise Refused("这篇帖子还在审核，通过后才能分享。")
        send_message(user, to, f"分享帖子：{post['title']}", post_id)
    if stay:
        return JSONResponse({"ok": sent})
    dest = safe_next(next, f"/forum/{post_id}")
    if not sent:
        return RedirectResponse(dest, status_code=303)
    join = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{join}shared=1", status_code=303)


@app.post("/forum/{post_id}/comments")
def add_comment(
    request: Request,
    post_id: int,
    body: str = Form(...),
    parent_id: str = Form(""),
):
    redirect = login_required(request, f"/forum/{post_id}")
    if redirect:
        return redirect
    user = current_user(request)
    body = body.strip()[:1200]
    if not body:
        return RedirectResponse(f"/forum/{post_id}", status_code=303)
    moderation.refuse_muted(user, body)
    pending = moderation.refuse_blocked_words(body)
    limits.hit("comment", user["id"], "评论太频繁了，")
    parent = int(parent_id) if parent_id.isdigit() else None
    original = body
    matched = REPLY_MARK.match(body)
    conn = connect()
    visible_post(conn, post_id, user)
    if parent is None and matched:
        target_name = matched.group(1).strip()
        hit = conn.execute(
            """
            SELECT id FROM comments
            WHERE post_id=? AND nickname=? AND pending=0
            ORDER BY id DESC LIMIT 1
            """,
            (post_id, target_name),
        ).fetchone()
        if hit:
            parent = int(hit["id"])
            body = matched.group(2).strip()[:1200]
        else:
            body = original
    if parent is not None:
        found = conn.execute(
            "SELECT id, pending FROM comments WHERE id=? AND post_id=?",
            (parent, post_id),
        ).fetchone()
        if found and found["pending"]:
            conn.close()
            raise Refused("这条评论还在审核，通过后才能回复。", original)
        if not found:
            parent = None
            body = original
    if not body:
        conn.close()
        return RedirectResponse(f"/forum/{post_id}", status_code=303)
    conn.execute(
        """
        INSERT INTO comments(post_id, user_id, nickname, body, created_at, parent_id, pending)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (post_id, user["id"], user["username"], body, now_iso(), parent, int(pending)),
    )
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    root = comment_root_id(conn, int(new_id)) if parent else None
    conn.close()
    if root and root != int(new_id):
        return RedirectResponse(f"/forum/{post_id}?thread={root}", status_code=303)
    return RedirectResponse(f"/forum/{post_id}", status_code=303)


def delete_comment_tree(conn, post_id: int, comment_id: int) -> bool:
    rows = conn.execute(
        "SELECT id, parent_id FROM comments WHERE post_id=?",
        (post_id,),
    ).fetchall()
    children: dict[int | None, list[int]] = {}
    known: set[int] = set()
    for row in rows:
        known.add(row["id"])
        children.setdefault(row["parent_id"], []).append(row["id"])
    if comment_id not in known:
        return False
    stack = [comment_id]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(children.get(current, []))
    conn.execute(
        f"DELETE FROM comments WHERE id IN ({','.join('?' for _ in seen)})",
        tuple(seen),
    )
    return True


def delete_post(conn, post_id: int) -> None:
    conn.execute("UPDATE messages SET post_id=NULL WHERE post_id=?", (post_id,))
    conn.execute("DELETE FROM posts WHERE id=?", (post_id,))


@app.post("/forum/{post_id}/delete")
def remove_post(request: Request, post_id: int, next: str = Form("")):
    stay = wants_stay(request)
    user = current_user(request)
    if not user:
        if stay:
            return JSONResponse({"ok": False}, status_code=401)
        return RedirectResponse(f"/me?next=/forum/{post_id}", status_code=303)
    conn = connect()
    row = conn.execute("SELECT id, user_id, title FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "帖子不存在")
    if not is_admin(user) and not owns(user, row["user_id"]):
        conn.close()
        if stay:
            return JSONResponse({"ok": False})
        return RedirectResponse(f"/forum/{post_id}", status_code=303)
    if not owns(user, row["user_id"]):
        moderation.tell(conn, row["user_id"], "管理员删除了你的帖子。", excerpt(row["title"], 40))
    delete_post(conn, post_id)
    conn.commit()
    conn.close()
    if stay:
        return JSONResponse({"ok": True})
    return RedirectResponse(safe_next(next, "/forum") if next else "/forum", status_code=303)


@app.post("/forum/{post_id}/comments/{comment_id}/delete")
def remove_comment(request: Request, post_id: int, comment_id: int):
    stay = wants_stay(request)
    user = current_user(request)
    if not user:
        if stay:
            return JSONResponse({"ok": False}, status_code=401)
        return RedirectResponse(f"/me?next=/forum/{post_id}", status_code=303)
    conn = connect()
    row = conn.execute(
        "SELECT id, user_id, body FROM comments WHERE id=? AND post_id=?",
        (comment_id, post_id),
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "评论不存在")
    if not is_admin(user) and not owns(user, row["user_id"]):
        conn.close()
        if stay:
            return JSONResponse({"ok": False})
        return RedirectResponse(f"/forum/{post_id}", status_code=303)
    if not delete_comment_tree(conn, post_id, comment_id):
        conn.close()
        raise HTTPException(404, "评论不存在")
    if not owns(user, row["user_id"]):
        moderation.tell(conn, row["user_id"], "管理员删除了你的评论。", excerpt(row["body"], 40))
    conn.commit()
    conn.close()
    if stay:
        return JSONResponse({"ok": True})
    return RedirectResponse(f"/forum/{post_id}", status_code=303)


@app.post("/forum/{post_id}/unsave")
def unsave_post(request: Request, post_id: int):
    stay = wants_stay(request)
    user = current_user(request)
    if not user:
        if stay:
            return JSONResponse({"ok": False}, status_code=401)
        return RedirectResponse("/me?next=/me", status_code=303)
    conn = connect()
    cur = conn.execute(
        "DELETE FROM post_saves WHERE user_id=? AND post_id=?",
        (user["id"], post_id),
    )
    removed = cur.rowcount > 0
    conn.commit()
    conn.close()
    if stay:
        return JSONResponse({"ok": removed})
    if not removed:
        return RedirectResponse("/me", status_code=303)
    return RedirectResponse("/me?removed=1", status_code=303)


@app.get("/me")
def me_page(
    request: Request,
    next: str = "/",
    error: str = "",
    notice: str = "",
    removed: str = "",
    deleted: str = "",
    shared: str = "",
):
    user = current_user(request)
    posts, favorites = cabinet(user["id"]) if user else ([], [])
    share_peers = []
    todo = 0
    if user:
        conn = connect()
        if is_admin(user):
            todo = moderation.todo_count(conn)
        share_peers = [
            {
                "id": int(row["id"]),
                "name": row["username"],
                "avatar": avatar_emoji(row["avatar"]),
            }
            for row in chat_peers(conn, user["id"])
        ]
        conn.close()
    return templates.TemplateResponse(
        "me.html",
        ctx(
            request,
            posts=posts,
            favorites=favorites,
            next_url=safe_next(next, "/"),
            error=error,
            notice=notice,
            removed=removed == "1",
            deleted=deleted == "1",
            shared=shared == "1",
            share_peers=share_peers,
            todo=todo,
        ),
    )


@app.get("/captcha/new")
def captcha_new():
    return JSONResponse({"token": captcha.new_token()}, headers={"Cache-Control": "no-store"})


@app.get("/captcha/{token}.png")
def captcha_picture(token: str):
    if not captcha.valid_token(token):
        raise HTTPException(404)
    return Response(captcha.picture(token), media_type="image/png", headers={"Cache-Control": "private, max-age=1800"})


@app.post("/me/register")
def me_register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    recovery: str = Form(""),
    next: str = Form("/"),
    captcha_id: str = Form(""),
    captcha_text: str = Form(""),
):
    next = safe_next(next, "/me")
    ip = limits.client_key(request)
    limits.check("register_ok_ip", ip, "这个网络今天注册的账号太多了，")
    limits.hit("captcha_ip", ip, "注册尝试太多了，")
    if captcha.passed(captcha_id, captcha_text):
        limits.hit("register_try_ip", ip, "注册太频繁了，")
        user, error = register_user(username, password, recovery)
    else:
        user, error = None, "验证码不对或已过期，请看新的图片再填一次"
    if error:
        return templates.TemplateResponse(
            "me.html",
            ctx(request, posts=[], next_url=next, error=error, notice="", typed_name=username[:16]),
            status_code=400,
        )
    try:
        limits.hit("register_ok_ip", ip, "")
    except RateLimited:
        pass  # 账号已经建好，同一瞬间的并发注册不再报错；下一次会被 check 拦住。
    start_session(request, user["id"])
    return RedirectResponse(next, status_code=303)


@app.post("/me/login")
def me_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
):
    next = safe_next(next, "/me")
    ip = limits.client_key(request)
    target = find_account(username)
    account = target["id"] if target else f"?{username.strip()[:16]}"
    # 先记次数再验密码，同时发来的大量请求也算得准；登录成功就清掉。
    limits.hit("login_ip", ip, "登录尝试太多了，")
    limits.hit("login_user_ip", f"{account}|{ip}", "这个账号输错太多次了，")
    limits.hit("login_user", account, "这个账号输错太多次了，")
    user = login_user(username, password)
    if not user:
        return templates.TemplateResponse(
            "me.html",
            ctx(request, posts=[], next_url=next, error="用户名或密码不对", notice=""),
            status_code=400,
        )
    if int(user["disabled"] or 0):
        return templates.TemplateResponse(
            "me.html",
            ctx(request, posts=[], next_url=next, error="这个账号已停用", notice=""),
            status_code=400,
        )
    limits.forget("login_user_ip", f"{account}|{ip}")
    limits.forget("login_user", account)
    start_session(request, user["id"])
    return RedirectResponse(next, status_code=303)


@app.post("/me/logout")
def me_logout(request: Request):
    request.session.clear()
    return RedirectResponse("/me", status_code=303)


def backup_state() -> dict | None:
    """上次备份的结果。本机没用过备份就不显示；服务器上没有记录要提醒。"""
    path = db_file().with_name("backup_status.json")
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        made = datetime.fromisoformat(status["at"])
        late = datetime.now(timezone.utc) - made > timedelta(hours=36)
        return {
            "good": bool(status["ok"]) and not late,
            "text": f"上次备份 {forum_when(status['at'])}，{status['message']}。"
            + ("已经超过一天半没有备份了。" if late else ""),
        }
    except (OSError, ValueError, KeyError, TypeError):
        if site_setting("SITE_HTTPS") != "1":
            return None
        return {"good": False, "text": "还没有备份过数据库。"}


@app.get("/admin")
def admin_page(request: Request, error: str = "", notice: str = ""):
    _user, redirect = require_admin(request, "/admin")
    if redirect:
        return redirect
    conn = connect()
    accounts = conn.execute(
        """
        SELECT u.id, u.username, u.created_at, u.role,
               COALESCE(u.disabled, 0) AS disabled, u.muted_until, u.password_hash='' AS closed,
               (SELECT COUNT(*) FROM posts p WHERE p.user_id = u.id) AS post_count
        FROM users u
        ORDER BY u.id
        """
    ).fetchall()
    todo = moderation.todo_count(conn)
    conn.close()
    accounts = [{**dict(row), "muted": bool(moderation.muted_text(row))} for row in accounts]
    return templates.TemplateResponse(
        "admin.html",
        ctx(request, accounts=accounts, todo=todo, error=error, notice=notice, backup=backup_state()),
    )


def admin_back(path: str, **said: str) -> RedirectResponse:
    query = "&".join(f"{key}={quote(value)}" for key, value in said.items())
    return RedirectResponse(f"{path}?{query}", status_code=303)


@app.post("/admin/users/{user_id}/mute")
def admin_mute(request: Request, user_id: int, days: str = Form(...)):
    _user, redirect = require_admin(request, "/admin")
    if redirect:
        return redirect
    if days != "0" and days not in moderation.MUTE_CHOICES:
        return admin_back("/admin", error="参数不对")
    conn = connect()
    target = conn.execute(
        "SELECT username, role FROM users WHERE id=? AND password_hash!=''", (user_id,)
    ).fetchone()
    if not target or target["role"] == "admin":
        conn.close()
        return admin_back("/admin", error="不能禁言管理员" if target else "账号不存在或已注销")
    until = "" if days == "0" else moderation.mute_end(days)
    conn.execute("UPDATE users SET muted_until=? WHERE id=?", (until, user_id))
    label = "永久禁言" if days == "forever" else f"禁言 {moderation.MUTE_CHOICES.get(days, '')}"
    line = f"管理员对你{label}，期间不能发帖、评论和私信。" if until else "你的禁言已经解除。"
    moderation.tell(conn, user_id, line)
    conn.commit()
    conn.close()
    said = f"已禁言 {target['username']}：{moderation.MUTE_CHOICES[days]}" if until else f"已解除 {target['username']} 的禁言"
    return admin_back("/admin", notice=said)


@app.get("/admin/review")
def admin_review(request: Request, error: str = "", notice: str = ""):
    _user, redirect = require_admin(request, "/admin/review")
    if redirect:
        return redirect
    conn = connect()
    waiting = moderation.pending_items(conn)
    reported = moderation.open_reports(conn)
    done = conn.execute(
        """
        SELECT r.kind, r.body, r.result, r.handled_at, t.username AS target_name, h.username AS handler
        FROM reports r
        LEFT JOIN users t ON t.id = r.target_user_id
        LEFT JOIN users h ON h.id = r.handled_by
        WHERE r.handled_at IS NOT NULL
        GROUP BY r.kind, r.target_id, r.handled_at
        ORDER BY r.handled_at DESC, r.id DESC LIMIT 20
        """
    ).fetchall()
    conn.close()
    return templates.TemplateResponse(
        "review.html",
        ctx(request, waiting=waiting, reported=reported, done=done, error=error, notice=notice),
    )


@app.get("/admin/feedback")
def admin_feedback(request: Request, show: str = "bad"):
    _user, redirect = require_admin(request, "/admin/feedback")
    if redirect:
        return redirect
    conn = connect()
    count = dict(conn.execute("SELECT helpful, COUNT(*) FROM ask_feedback GROUP BY helpful").fetchall())
    rows = conn.execute(
        f"""
        SELECT question, answer, mode, helpful, created_at FROM ask_feedback
        {"" if show == "all" else "WHERE helpful=0"} ORDER BY id DESC LIMIT 100
        """
    ).fetchall()
    conn.close()
    return templates.TemplateResponse(
        "feedback.html", ctx(request, rows=rows, show=show, good=count.get(1, 0), bad=count.get(0, 0))
    )


def remove_target(conn, kind: str, target_id: int) -> None:
    if kind == "post":
        delete_post(conn, target_id)
    elif kind == "message":
        conn.execute("DELETE FROM messages WHERE id=?", (target_id,))
    else:
        row = conn.execute("SELECT post_id FROM comments WHERE id=?", (target_id,)).fetchone()
        if row:
            delete_comment_tree(conn, row["post_id"], target_id)


@app.post("/admin/pending/{kind}/{target_id}")
def admin_pending(request: Request, kind: str, target_id: int, act: str = Form(...), reason: str = Form("")):
    _user, redirect = require_admin(request, "/admin/review")
    if redirect:
        return redirect
    table = {"post": "posts", "comment": "comments"}.get(kind)
    if not table or act not in ("pass", "reject") or (reason and reason not in moderation.REPORT_REASONS):
        return admin_back("/admin/review", error="参数不对")
    conn = connect()
    row = conn.execute(f"SELECT * FROM {table} WHERE id=? AND pending=1", (target_id,)).fetchone()
    if not row:
        conn.close()
        return admin_back("/admin/review", error="这条已经处理过，或作者自己删掉了")
    if act == "pass":
        # 时间改成公开的时刻，被回复的人才会收到未读提醒。
        conn.execute(f"UPDATE {table} SET pending=0, created_at=? WHERE id=?", (now_iso(), target_id))
    else:
        remove_target(conn, kind, target_id)
        moderation.tell(
            conn,
            row["user_id"],
            f"你的{moderation.KIND_NAMES[kind]}没有通过审核，已经删除。" + (f"原因：{reason}。" if reason else ""),
            excerpt(row["title"] if kind == "post" else row["body"], 40),
        )
    conn.commit()
    conn.close()
    return admin_back("/admin/review", notice="已公开" if act == "pass" else "已删除")


@app.post("/admin/reports/{kind}/{target_id}")
def admin_report(
    request: Request,
    kind: str,
    target_id: int,
    act: str = Form(...),
    remove: str = Form(""),
    mute: str = Form(""),
):
    user, redirect = require_admin(request, "/admin/review")
    if redirect:
        return redirect
    if act not in ("ignore", "punish") or (mute and mute not in moderation.MUTE_CHOICES):
        return admin_back("/admin/review", error="参数不对")
    if act == "punish" and not remove and not mute:
        return admin_back("/admin/review", error="请先勾选删除内容，或选择禁言时间")
    conn = connect()
    row = conn.execute(
        """
        SELECT r.target_user_id, u.role FROM reports r LEFT JOIN users u ON u.id = r.target_user_id
        WHERE r.kind=? AND r.target_id=? AND r.handled_at IS NULL
        """,
        (kind, target_id),
    ).fetchone()
    if not row:
        conn.close()
        return admin_back("/admin/review", error="这条举报已经处理过")
    result = "没有违规"
    if act == "punish":
        if mute and (not row["target_user_id"] or row["role"] == "admin"):
            conn.close()
            return admin_back("/admin/review", error="不能禁言管理员或没有账号的作者")
        steps = []
        if remove:
            remove_target(conn, kind, target_id)
            steps.append("删除内容")
        if mute:
            conn.execute(
                "UPDATE users SET muted_until=? WHERE id=?",
                (moderation.mute_end(mute), row["target_user_id"]),
            )
            steps.append(f"禁言{moderation.MUTE_CHOICES[mute]}")
        result = "，".join(steps)
    reports = conn.execute(
        "SELECT reporter_id, reason, body FROM reports WHERE kind=? AND target_id=? AND handled_at IS NULL",
        (kind, target_id),
    ).fetchall()
    if act == "punish":
        reasons = "、".join(dict.fromkeys(item["reason"] for item in reports))
        # 不提「被举报」：私信只有收信人能举报，一提就知道是谁。
        moderation.tell(
            conn,
            row["target_user_id"],
            f"你的{moderation.KIND_NAMES[kind]}违反了社区规则，管理员的处理：{result}。原因：{reasons}。",
            excerpt(reports[0]["body"], 40),
        )
    for item in reports:
        said = "已经处理，谢谢。" if act == "punish" else "管理员看过了，没有发现违规。"
        moderation.tell(conn, item["reporter_id"], f"你举报的{moderation.KIND_NAMES[kind]}{said}")
    conn.execute(
        """
        UPDATE reports SET result=?, handled_by=?, handled_at=?
        WHERE kind=? AND target_id=? AND handled_at IS NULL
        """,
        (result, user["id"], now_iso(), kind, target_id),
    )
    conn.commit()
    conn.close()
    return admin_back("/admin/review", notice=f"已处理：{result}")


@app.get("/report")
def report_page(request: Request, kind: str, id: int, back: str = "/forum"):
    back = safe_next(back, "/forum")
    redirect = login_required(request, f"/report?kind={quote(kind)}&id={id}&back={quote(back, safe='')}")
    if redirect:
        return redirect
    conn = connect()
    target = moderation.report_target(conn, kind, id, current_user(request)["id"])
    conn.close()
    if not target:
        raise HTTPException(404, "没有可以举报的内容")
    return templates.TemplateResponse(
        "report.html",
        ctx(request, kind=kind, target=target, back=back, reasons=moderation.REPORT_REASONS),
    )


@app.post("/report")
def report_send(
    request: Request,
    kind: str = Form(...),
    id: int = Form(...),
    reason: str = Form(...),
    note: str = Form(""),
    back: str = Form("/forum"),
):
    back = safe_next(back, "/forum")
    redirect = login_required(request, back)
    if redirect:
        return redirect
    user = current_user(request)
    if reason not in moderation.REPORT_REASONS:
        raise HTTPException(400, "请选择举报原因")
    limits.hit("report", user["id"], "今天举报的次数太多了，")
    conn = connect()
    target = moderation.report_target(conn, kind, id, user["id"])
    if not target:
        conn.close()
        raise HTTPException(404, "没有可以举报的内容")
    conn.execute(
        """
        INSERT OR IGNORE INTO reports(
            reporter_id, kind, target_id, target_user_id, post_id, body, reason, note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user["id"], kind, id, target["user_id"], target["post_id"],
            target["body"], reason, note.strip()[:200], now_iso(),
        ),
    )
    conn.commit()
    conn.close()
    return templates.TemplateResponse("report.html", ctx(request, done=True, back=back))


@app.post("/u/{user_id}/block")
def block_user(request: Request, user_id: int, on: int = Form(...), next: str = Form("")):
    back = safe_next(next, f"/u/{user_id:04d}")
    redirect = login_required(request, back)
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    if user_id == user["id"] or not conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        conn.close()
        raise HTTPException(404, "没有这个账号")
    if on:
        conn.execute(
            "INSERT OR IGNORE INTO blocks(user_id, blocked_id, created_at) VALUES (?, ?, ?)",
            (user["id"], user_id, now_iso()),
        )
    else:
        conn.execute("DELETE FROM blocks WHERE user_id=? AND blocked_id=?", (user["id"], user_id))
    conn.commit()
    conn.close()
    return RedirectResponse(back, status_code=303)


@app.post("/admin/users/{user_id}")
def admin_user_state(request: Request, user_id: int, disabled: int = Form(...)):
    user, redirect = require_admin(request, "/admin")
    if redirect:
        return redirect
    if disabled not in (0, 1):
        return RedirectResponse(f"/admin?error={quote('参数不对')}", status_code=303)
    conn = connect()
    target = conn.execute(
        "SELECT id, role FROM users WHERE id=? AND password_hash!=''",
        (user_id,),
    ).fetchone()
    if not target:
        conn.close()
        return RedirectResponse(f"/admin?error={quote('账号不存在或已注销')}", status_code=303)
    if target["id"] == user["id"] or (target["role"] or "") == "admin":
        conn.close()
        return RedirectResponse(f"/admin?error={quote('不能停用这个管理员账号')}", status_code=303)
    conn.execute("UPDATE users SET disabled=? WHERE id=?", (disabled, user_id))
    conn.commit()
    conn.close()
    notice = "已停用" if disabled else "已恢复"
    return RedirectResponse(f"/admin?notice={quote(notice)}", status_code=303)


@app.post("/me/avatar")
def me_avatar(request: Request, avatar: str = Form(...)):
    redirect = login_required(request, "/me")
    if redirect:
        return redirect
    user = current_user(request)
    set_avatar(user["id"], avatar)
    return RedirectResponse("/me", status_code=303)


@app.get("/me/settings")
def me_settings(request: Request, error: str = "", notice: str = ""):
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    conn = connect()
    blocked = conn.execute(
        """
        SELECT u.id, u.username, COALESCE(u.avatar, 'farmer') AS avatar
        FROM blocks b JOIN users u ON u.id = b.blocked_id
        WHERE b.user_id=? ORDER BY b.created_at DESC
        """,
        (current_user(request)["id"],),
    ).fetchall()
    conn.close()
    return templates.TemplateResponse(
        "settings.html",
        ctx(
            request, error=error, notice=notice, blocked=blocked,
            waiting_email=email_codes.waiting_email(current_user(request)["id"], "bind"),
        ),
    )


@app.post("/me/username")
def me_username(request: Request, username: str = Form(...)):
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    error = change_username(user["id"], username)
    if error:
        return RedirectResponse(f"/me/settings?error={quote(error)}", status_code=303)
    return RedirectResponse(f"/me/settings?notice={quote('用户名已更新，序号不变')}", status_code=303)


@app.get("/u/{tag}")
def public_profile(request: Request, tag: str):
    user = get_user_by_handle(tag)
    if not user:
        raise HTTPException(404, "没有这个账号")
    viewer = current_user(request)
    viewer_id = viewer["id"] if viewer else 0
    conn = connect()
    posts = conn.execute(
        "SELECT id, title, created_at, pending FROM posts WHERE user_id=? AND (pending=0 OR user_id=?) ORDER BY id DESC",
        (user["id"], viewer_id),
    ).fetchall()
    blocked = moderation.has_blocked(conn, viewer_id, user["id"])
    conn.close()
    return templates.TemplateResponse(
        "profile.html",
        ctx(request, profile=user, posts=posts, blocked=blocked),
    )


def activity_notices(conn, user_id: int):
    mention = re.compile(rf"(?<!\d)@(?:{int(user_id):04d}|{int(user_id)})(?!\d)")
    comments = conn.execute(
        """
        SELECT c.id, c.post_id, c.body, c.created_at, c.parent_id,
               p.title AS title, p.user_id AS post_owner,
               COALESCE(u.username, c.nickname) AS name,
               COALESCE(u.avatar, 'farmer') AS avatar,
               parent.user_id AS parent_owner
        FROM comments c
        JOIN posts p ON p.id = c.post_id
        LEFT JOIN users u ON u.id = c.user_id
        LEFT JOIN comments parent ON parent.id = c.parent_id
        WHERE (c.user_id IS NULL OR c.user_id != ?) AND c.pending=0 AND p.pending=0
          AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.user_id=? AND b.blocked_id=c.user_id)
        ORDER BY c.id DESC
        """,
        (user_id, user_id),
    ).fetchall()
    items = []
    for row in comments:
        body = row["body"] or ""
        mentioned = bool(mention.search(body))
        on_my_post = row["parent_id"] is None and row["post_owner"] == user_id
        reply_to_me = row["parent_owner"] is not None and row["parent_owner"] == user_id
        if not (mentioned or on_my_post or reply_to_me):
            continue
        matched = REPLY_MARK.match(body.strip())
        spoken = matched.group(2).strip() if matched else body.strip()
        items.append(
            {
                "name": row["name"],
                "avatar": row["avatar"],
                "line": "@了你" if mentioned else spoken,
                "created_at": row["created_at"],
                "post_id": row["post_id"],
                "title": row["title"],
                "thread": comment_root_id(conn, row["id"]),
            }
        )
    posts = conn.execute(
        """
        SELECT p.id, p.title, p.body, p.created_at,
               COALESCE(u.username, p.nickname) AS name,
               COALESCE(u.avatar, 'farmer') AS avatar
        FROM posts p
        LEFT JOIN users u ON u.id = p.user_id
        WHERE (p.user_id IS NULL OR p.user_id != ?) AND p.pending=0
          AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.user_id=? AND b.blocked_id=p.user_id)
        ORDER BY p.id DESC
        """,
        (user_id, user_id),
    ).fetchall()
    for row in posts:
        if not mention.search(row["body"] or ""):
            continue
        items.append(
            {
                "name": row["name"],
                "avatar": row["avatar"],
                "line": "@了你",
                "created_at": row["created_at"],
                "post_id": row["id"],
                "title": row["title"],
                "thread": None,
            }
        )
    notices = conn.execute(
        "SELECT line, title, created_at FROM admin_notices WHERE user_id=? ORDER BY id DESC", (user_id,)
    ).fetchall()
    items += [{**dict(row), "name": "管理员", "avatar": "", "post_id": None, "thread": None} for row in notices]
    items.sort(key=lambda item: item["created_at"] or "", reverse=True)
    return items


def _stamp_unread(conn, table: str, user_id: int, items) -> bool:
    row = conn.execute(
        f"SELECT read_at FROM {table} WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if row is None:
        return bool(items)
    stamp = row["read_at"] or ""
    return any((item["created_at"] or "") > stamp for item in items)


def _mark_stamp(conn, table: str, user_id: int) -> None:
    conn.execute(
        f"""
        INSERT INTO {table}(user_id, read_at) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET read_at=excluded.read_at
        """,
        (user_id, now_iso()),
    )
    conn.commit()


def notices_unread(conn, user_id: int) -> bool:
    return _stamp_unread(conn, "notice_reads", user_id, activity_notices(conn, user_id))


def mark_notices_read(conn, user_id: int) -> None:
    _mark_stamp(conn, "notice_reads", user_id)


def like_notices(conn, user_id: int):
    rows = conn.execute(
        """
        SELECT l.created_at, l.post_id, p.title,
               u.username AS name, COALESCE(u.avatar, 'farmer') AS avatar
        FROM post_likes l
        JOIN posts p ON p.id = l.post_id
        JOIN users u ON u.id = l.user_id
        WHERE p.user_id = ? AND l.user_id != ?
          AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.user_id=? AND b.blocked_id=l.user_id)
        ORDER BY l.created_at DESC
        """,
        (user_id, user_id, user_id),
    ).fetchall()
    return [
        {
            "name": row["name"],
            "avatar": row["avatar"],
            "line": "赞了你",
            "created_at": row["created_at"],
            "post_id": row["post_id"],
            "title": row["title"],
            "thread": None,
        }
        for row in rows
    ]


def likes_unread(conn, user_id: int) -> bool:
    return _stamp_unread(conn, "like_reads", user_id, like_notices(conn, user_id))


def mark_likes_read(conn, user_id: int) -> None:
    _mark_stamp(conn, "like_reads", user_id)


def latest_message(conn, user_id: int) -> int:
    """和这个人有关的最后一条私信编号。聊天页拿它判断有没有新消息。"""
    row = conn.execute(
        """
        SELECT MAX(
            COALESCE((SELECT MAX(id) FROM messages WHERE sender_id=?), 0),
            COALESCE((SELECT MAX(id) FROM messages WHERE recipient_id=?), 0)
        ) AS latest
        """,
        (user_id, user_id),
    ).fetchone()
    return int(row["latest"])


def with_times(messages, gap_minutes: int = 10) -> list[dict]:
    """隔了一阵才说的话，前面标一次时间；连着说的不重复标。"""
    items = []
    last = None
    for row in messages:
        item = dict(row)
        try:
            moment = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except ValueError:
            moment = None
        near = moment and last and moment - last < timedelta(minutes=gap_minutes)
        item["when"] = "" if near else forum_when(row["created_at"])
        last = moment
        items.append(item)
    return items


def conversations(conn, user_id: int):
    rows = conn.execute(
        """
        SELECT m.id, m.sender_id, m.recipient_id, m.body, m.post_id, m.created_at, m.seen,
               u.id AS peer_id, u.username AS peer_name, COALESCE(u.avatar, 'farmer') AS peer_avatar
        FROM messages m
        JOIN users u ON u.id = CASE WHEN m.sender_id = ? THEN m.recipient_id ELSE m.sender_id END
        WHERE m.sender_id = ? OR m.recipient_id = ?
        ORDER BY m.id DESC
        """,
        (user_id, user_id, user_id),
    ).fetchall()
    fresh = {
        row["peer_id"]
        for row in rows
        if row["sender_id"] != user_id and int(row["seen"] or 0) == 0
    }
    seen = set()
    items = []
    for row in rows:
        if row["peer_id"] in seen:
            continue
        seen.add(row["peer_id"])
        item = dict(row)
        item["unread"] = row["peer_id"] in fresh
        items.append(item)
    return items


@app.get("/notices")
def notices_page(request: Request, next: str = "/chat"):
    back = safe_next(next, "/chat")
    redirect = login_required(request, f"/notices?next={quote(back)}")
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    items = activity_notices(conn, user["id"])
    mark_notices_read(conn, user["id"])
    conn.close()
    return templates.TemplateResponse(
        "notices.html",
        ctx(request, items=items, back=back, heading="消息", empty="还没有消息。", list_path="/notices"),
    )


@app.get("/likes")
def likes_page(request: Request, next: str = "/chat"):
    back = safe_next(next, "/chat")
    redirect = login_required(request, f"/likes?next={quote(back)}")
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    items = like_notices(conn, user["id"])
    mark_likes_read(conn, user["id"])
    conn.close()
    return templates.TemplateResponse(
        "notices.html",
        ctx(request, items=items, back=back, heading="点赞", empty="还没有点赞。", list_path="/likes"),
    )


@app.get("/api/chat/latest")
def chat_latest(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    conn = connect()
    latest = latest_message(conn, user["id"])
    conn.close()
    return JSONResponse({"latest": latest}, headers={"Cache-Control": "no-store"})


@app.get("/chat")
def chat_home(request: Request):
    redirect = login_required(request, "/chat")
    if redirect:
        return redirect
    user = current_user(request)
    conn = connect()
    latest = latest_message(conn, user["id"])
    threads = conversations(conn, user["id"])
    unread = notices_unread(conn, user["id"])
    liked = likes_unread(conn, user["id"])
    conn.close()
    return templates.TemplateResponse(
        "chat.html",
        ctx(request, threads=threads, peer=None, messages=[], unread=unread, likes_unread=liked, latest=latest),
    )


@app.get("/chat/{peer_id}")
def chat_thread(request: Request, peer_id: int):
    redirect = login_required(request, f"/chat/{peer_id}")
    if redirect:
        return redirect
    user = current_user(request)
    if peer_id == user["id"]:
        return RedirectResponse("/chat", status_code=303)
    conn = connect()
    peer = conn.execute(
        "SELECT id, username, COALESCE(avatar, 'farmer') AS avatar FROM users WHERE id=?",
        (peer_id,),
    ).fetchone()
    if not peer:
        conn.close()
        raise HTTPException(404, "没有这个账号")
    # 先记编号再取消息：中间刚好来了新的，页面下次检查还会补上。
    latest = latest_message(conn, user["id"])
    conn.execute(
        "UPDATE messages SET seen=1 WHERE recipient_id=? AND sender_id=?",
        (user["id"], peer_id),
    )
    conn.commit()
    messages = conn.execute(
        """
        SELECT m.*, p.title AS post_title
        FROM messages m
        LEFT JOIN posts p ON p.id = m.post_id
        WHERE (m.sender_id=? AND m.recipient_id=?) OR (m.sender_id=? AND m.recipient_id=?)
        ORDER BY m.id
        """,
        (user["id"], peer_id, peer_id, user["id"]),
    ).fetchall()
    threads = conversations(conn, user["id"])
    unread = notices_unread(conn, user["id"])
    liked = likes_unread(conn, user["id"])
    chat_note = moderation.muted_text(user) or moderation.chat_state(conn, user, peer_id)[0]
    blocked = moderation.has_blocked(conn, user["id"], peer_id)
    conn.close()
    return templates.TemplateResponse(
        "chat.html",
        ctx(
            request, threads=threads, peer=peer, messages=with_times(messages), unread=unread, likes_unread=liked,
            chat_note=chat_note, blocked=blocked, latest=latest,
        ),
    )


def send_message(user, peer_id: int, body: str, post_id: int | None = None) -> None:
    """所有私信都从这里发出：禁言、拉黑、陌生人限制、敏感词和次数都在这里检查。"""
    moderation.refuse_muted(user, body)
    conn = connect()
    try:
        stranger = moderation.refuse_chat(conn, user, peer_id, body)
        moderation.refuse_blocked_words(body)
        if stranger:
            limits.hit("stranger", user["id"], "今天主动私信的陌生人太多了，")
        limits.hit("message", user["id"], "私信发得太频繁了，")
        # 锁住再查一遍，同时发来的几条也只会成功一条。
        conn.execute("BEGIN IMMEDIATE")
        moderation.refuse_chat(conn, user, peer_id, body)
        conn.execute(
            """
            INSERT INTO messages(sender_id, recipient_id, body, post_id, created_at, seen)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (user["id"], peer_id, body, post_id, now_iso()),
        )
        conn.commit()
    finally:
        conn.close()


@app.post("/chat/{peer_id}")
def chat_send(request: Request, peer_id: int, body: str = Form(...)):
    redirect = login_required(request, f"/chat/{peer_id}")
    if redirect:
        return redirect
    user = current_user(request)
    body = body.strip()[:1200]
    if peer_id == user["id"] or not body:
        return RedirectResponse(f"/chat/{peer_id}", status_code=303)
    conn = connect()
    peer = conn.execute("SELECT id FROM users WHERE id=?", (peer_id,)).fetchone()
    if not peer:
        conn.close()
        raise HTTPException(404, "没有这个账号")
    conn.close()
    send_message(user, peer_id, body)
    return RedirectResponse(f"/chat/{peer_id}", status_code=303)


@app.post("/me/password")
def me_password(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...),
):
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    limits.hit("password", user["id"], "改密码尝试太多次了，")
    error = change_password(user["id"], old_password, new_password)
    if error:
        return RedirectResponse(f"/me/settings?error={quote(error)}", status_code=303)
    start_session(request, user["id"])
    return RedirectResponse(f"/me/settings?notice={quote('密码已更新，其他设备需要重新登录')}", status_code=303)


@app.post("/me/recovery")
def me_recovery(request: Request, recovery: str = Form(...)):
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    error = set_recovery(user["id"], recovery)
    if error:
        return RedirectResponse(f"/me/settings?error={quote(error)}", status_code=303)
    return RedirectResponse(f"/me/settings?notice={quote('安全口令已保存')}", status_code=303)


@app.post("/me/close")
def me_close(request: Request, password: str = Form(...)):
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    limits.hit("password", user["id"], "密码尝试太多次了，")
    error = close_account(user["id"], password)
    if error:
        return settings_back(error=error)
    request.session.clear()
    return RedirectResponse(f"/me?notice={quote('账号已注销，个人信息已删除')}", status_code=303)


def settings_back(anchor: str = "", **said: str) -> RedirectResponse:
    query = "&".join(f"{key}={quote(value)}" for key, value in said.items())
    return RedirectResponse(f"/me/settings?{query}{anchor}", status_code=303)


def mail_required() -> None:
    if not mailer.enabled():
        raise HTTPException(404, "还没有开通邮箱功能")


def warn_old_email(tasks: BackgroundTasks, user) -> None:
    """换绑或解绑时告诉原来的邮箱，万一不是本人操作也能发现。"""
    if user["email"]:
        text = f"你的账号「{user['username']}」刚刚不再使用这个邮箱。\n\n如果不是你本人操作，请尽快用安全口令重置密码。"
        tasks.add_task(mailer.send_quietly, user["email"], "邮箱已解除绑定", text)


@app.post("/me/email")
def email_send(request: Request, email: str = Form(...), password: str = Form(...)):
    mail_required()
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    address = email_codes.clean_email(email)
    if not address:
        return settings_back(error="邮箱格式不对")
    if address == user["email"]:
        return settings_back(error="已经绑定了这个邮箱")
    # 要密码：别人碰到你没退出的电脑，也不能把邮箱换成他自己的。
    limits.hit("password", user["id"], "密码输错太多次了，")
    if not password_matches(user["id"], password):
        return settings_back(error="当前密码不对")
    limits.hit("mail_ip", limits.client_key(request), "这个网络发的邮件太多了，")
    limits.hit("mail_bind", user["id"], "验证码发得太频繁了，")
    code = email_codes.create(user["id"], "bind", address)
    text = (
        f"你正在给账号「{user['username']}」绑定这个邮箱。\n\n验证码：{code}\n\n10 分钟内有效。"
        "如果不是你本人操作，不用理会这封邮件。"
    )
    try:
        mailer.send(address, "绑定邮箱的验证码", text)
    except mailer.MailError:
        email_codes.drop(user["id"], "bind")
        return settings_back(error="邮件没发出去，请检查邮箱地址，或过一会儿再试")
    return settings_back("#email", notice="验证码已发送，请到邮箱查看")


@app.post("/me/email/confirm")
def email_confirm(request: Request, tasks: BackgroundTasks, code: str = Form(...)):
    mail_required()
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    address = email_codes.use(user["id"], "bind", code)
    if not address:
        return settings_back(error="验证码不对或已过期。连续输错 5 次要重新获取")
    # 到这里已经证明邮箱是本人的，可以说明被占用。
    if not email_codes.bind(user["id"], address):
        return settings_back(error="这个邮箱已经绑定了别的账号")
    warn_old_email(tasks, user)
    return settings_back(notice="邮箱已绑定，忘记密码时可以用它找回")


@app.post("/me/email/remove")
def email_remove(request: Request, tasks: BackgroundTasks, password: str = Form(...)):
    mail_required()
    redirect = login_required(request, "/me/settings")
    if redirect:
        return redirect
    user = current_user(request)
    limits.hit("password", user["id"], "密码输错太多次了，")
    if not password_matches(user["id"], password):
        return settings_back(error="当前密码不对")
    email_codes.bind(user["id"], "")
    email_codes.drop(user["id"], "reset")
    warn_old_email(tasks, user)
    return settings_back(notice="邮箱已解除绑定")


def reset_account(name: str):
    """找回密码时可以填用户名、序号或邮箱。返回（账号, 计次用的名字）。"""
    address = email_codes.clean_email(name)
    target = (get_user_by_email(address) if address else None) or find_account(name)
    return target, target["id"] if target else f"?{name.strip()[:64]}"


def after_reset(request: Request, user_id: int) -> None:
    """密码刚重置好，之前输错的次数清掉，马上就能登录。"""
    limits.forget("login_user_ip", f"{user_id}|{limits.client_key(request)}")
    limits.forget("login_user", user_id)


@app.post("/me/forgot/email")
def forgot_email(request: Request, tasks: BackgroundTasks, account: str = Form(...)):
    mail_required()
    target, key = reset_account(account)
    limits.hit("mail_ip", limits.client_key(request), "这个网络发的邮件太多了，")
    limits.hit("mail_reset", key, "验证码发得太频繁了，")
    limits.check("mail_total", "all", "今天的邮件已经发完了，", mailer.daily_rule())
    if target and target["email"] and not int(target["disabled"] or 0):
        code = email_codes.create(target["id"], "reset", target["email"])
        text = (
            f"有人正在重置账号「{target['username']}」的密码。\n\n验证码：{code}\n\n10 分钟内有效。"
            "如果不是你本人操作，不用理会这封邮件，也不要把验证码告诉别人。"
        )
        # 放到后台发：不管账号存不存在，网页都一样快，看不出区别。
        tasks.add_task(mailer.send_quietly, target["email"], "重置密码的验证码", text)
    return templates.TemplateResponse(
        "forgot.html", ctx(request, error="", notice="", account=account.strip()[:254])
    )


@app.post("/me/forgot/email/confirm")
def forgot_email_confirm(
    request: Request,
    account: str = Form(...),
    code: str = Form(...),
    new_password: str = Form(...),
):
    mail_required()
    limits.hit("forgot_ip", limits.client_key(request), "找回密码尝试太多了，")
    target, _key = reset_account(account)
    error = ""
    if len(new_password) < 6:
        error = "新密码至少 6 位"  # 先查这个，免得白白用掉验证码
    else:
        address = email_codes.use(target["id"], "reset", code) if target else ""
        if not address or address != target["email"] or int(target["disabled"] or 0):
            error = "验证码不对或已过期。连续输错 5 次要重新获取"
    if error:
        return templates.TemplateResponse(
            "forgot.html",
            ctx(request, error=error, notice="", account=account.strip()[:254]),
            status_code=400,
        )
    conn = connect()
    store_password(conn, target["id"], new_password)
    conn.commit()
    conn.close()
    after_reset(request, target["id"])
    return templates.TemplateResponse(
        "forgot.html",
        ctx(request, error="", notice=f"账号「{target['username']}」的密码已重置，请用新密码登录。", finished=True),
    )


@app.get("/me/forgot")
def forgot_page(request: Request, error: str = ""):
    if current_user(request):
        return RedirectResponse("/me", status_code=303)
    return templates.TemplateResponse("forgot.html", ctx(request, error=error, notice=""))


@app.post("/me/forgot")
def forgot_submit(
    request: Request,
    username: str = Form(...),
    recovery: str = Form(...),
    new_password: str = Form(...),
):
    target = find_account(username)
    account = target["id"] if target else f"?{username.strip()[:16]}"
    limits.hit("forgot_ip", limits.client_key(request), "找回密码尝试太多了，")
    # 按账号锁，换网络也不能接着试；锁住时口令对了也不放行。
    limits.hit("forgot_user", account, "这个账号的安全口令输错太多次，已暂时锁定，")
    error = reset_password(username, recovery, new_password)
    if error:
        return templates.TemplateResponse(
            "forgot.html",
            ctx(request, error=error, notice=""),
            status_code=400,
        )
    limits.forget("forgot_user", account)
    after_reset(request, target["id"])
    return templates.TemplateResponse(
        "forgot.html",
        ctx(request, error="", notice="密码已重置，请用新密码登录。", finished=True),
    )


@app.get("/privacy")
def privacy_page(request: Request):
    cloud = chat_model.provider() == "cloud"
    return templates.TemplateResponse(
        "privacy.html", ctx(request, cloud_model=chat_model.cloud_model() if cloud else "")
    )


@app.get("/ask")
def ask_page():
    return RedirectResponse("/wiki", status_code=302)


class AskTurn(BaseModel):
    q: str = Field(min_length=1, max_length=500)
    a: str = Field(max_length=2000)


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    history: list[AskTurn] = Field(default_factory=list)


class AskFeedback(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(max_length=6000)
    mode: str = Field(max_length=20)
    helpful: bool


@app.post("/api/ask")
def api_ask(request: Request, payload: AskBody):
    user = current_user(request)
    limits.limit_ask(request, user)
    question = payload.question.strip()
    previous = request.session.get("ask_last") or {}
    offset = int(previous.get("n") or 0) + 1 if previous.get("q") == question else 0
    request.session["ask_last"] = {"q": question, "n": offset}
    return answer_question(question, offset, spend=lambda: limits.spend_ai(request, user))


@app.post("/api/ask/stream")
def api_ask_stream(request: Request, payload: AskBody):
    user = current_user(request)
    limits.limit_ask(request, user)
    question = payload.question.strip()
    previous = request.session.get("ask_last") or {}
    offset = int(previous.get("n") or 0) + 1 if previous.get("q") == question else 0
    request.session["ask_last"] = {"q": question, "n": offset}
    history = [{"q": turn.q, "a": turn.a} for turn in payload.history][-3:]

    def gen():
        try:
            for event in stream_answer(question, offset, history, lambda: limits.spend_ai(request, user)):
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        except Exception:
            yield (
                "data: "
                + json.dumps(
                    {"kind": "error", "message": "回答生成中断，请再问一次。"},
                    ensure_ascii=False,
                )
                + "\n\n"
            )

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/ask/feedback")
def api_ask_feedback(request: Request, payload: AskFeedback):
    limits.hit("feedback", limits.client_key(request), "反馈太频繁了，")
    if not payload.helpful:
        answer_cache.forget(payload.question)
    conn = connect()
    conn.execute(
        "INSERT INTO ask_feedback(question, answer, mode, helpful, created_at) VALUES(?,?,?,?,?)",
        (
            payload.question.strip()[:500],
            payload.answer[:6000],
            payload.mode[:20],
            1 if payload.helpful else 0,
            now_iso(),
        ),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/ask/status")
def api_ask_status(tasks: BackgroundTasks):
    status = {
        "ollama": False,
        "embed_ready": False,
        "chat_ready": False,
        "index_ready": False,
        "last_sync": last_sync(),
        "wiki_count": wiki_count(),
        "prefer_ollama": _prefer_ollama(),
        "provider": chat_model.provider(),
    }
    if chat_model.provider() == "cloud":
        status["chat_ready"] = not chat_model.unavailable()
        status["quota_out"] = chat_model.quota_out()
        if status["quota_out"]:
            tasks.add_task(chat_model.recheck_quota)  # 先回页面，再在后台试
        return status
    try:
        names = ollama_model_names()
        status["ollama"] = names is not None
        if names:
            status["embed_ready"] = _model_ready(names, embed_model_name())
            status["chat_ready"] = _model_ready(names, chat_model_name())
    except Exception:
        pass
    try:
        status["index_ready"] = index_is_current()
    except Exception:
        pass
    return status
