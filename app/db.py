from __future__ import annotations

import os
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "app.db"
_DB_FILE: Path | None = None


def db_file() -> Path:
    global _DB_FILE
    if _DB_FILE is not None:
        return _DB_FILE
    if os.environ.get("VERCEL"):
        folder = Path("/tmp/stardew-qa")
        folder.mkdir(parents=True, exist_ok=True)
        _DB_FILE = folder / "app.db"
        return _DB_FILE
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _DB_FILE = DB_PATH
    return _DB_FILE


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_file())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    return conn


def init_db() -> None:
    conn = connect()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wiki_pages (
            pageid INTEGER PRIMARY KEY,
            title TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            summary TEXT NOT NULL,
            body TEXT NOT NULL,
            lastrevid INTEGER,
            synced_at TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS wiki_fts USING fts5(
            title,
            body,
            content='wiki_pages',
            content_rowid='pageid'
        );

        CREATE TRIGGER IF NOT EXISTS wiki_ai AFTER INSERT ON wiki_pages BEGIN
            INSERT INTO wiki_fts(rowid, title, body) VALUES (new.pageid, new.title, new.body);
        END;
        CREATE TRIGGER IF NOT EXISTS wiki_ad AFTER DELETE ON wiki_pages BEGIN
            INSERT INTO wiki_fts(wiki_fts, rowid, title, body)
            VALUES('delete', old.pageid, old.title, old.body);
        END;
        CREATE TRIGGER IF NOT EXISTS wiki_au AFTER UPDATE ON wiki_pages BEGIN
            INSERT INTO wiki_fts(wiki_fts, rowid, title, body)
            VALUES('delete', old.pageid, old.title, old.body);
            INSERT INTO wiki_fts(rowid, title, body) VALUES (new.pageid, new.title, new.body);
        END;

        CREATE TABLE IF NOT EXISTS wiki_entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            subcategory TEXT,
            attributes TEXT
        );

        CREATE TABLE IF NOT EXISTS wiki_facts (
            pageid INTEGER NOT NULL REFERENCES wiki_pages(pageid) ON DELETE CASCADE,
            field TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (pageid, field)
        );

        CREATE TABLE IF NOT EXISTS wiki_fact_items (
            pageid INTEGER NOT NULL REFERENCES wiki_pages(pageid) ON DELETE CASCADE,
            field TEXT NOT NULL,
            item TEXT NOT NULL,
            sort INTEGER NOT NULL,
            PRIMARY KEY (pageid, field, sort)
        );

        CREATE TABLE IF NOT EXISTS wiki_sections (
            pageid INTEGER NOT NULL REFERENCES wiki_pages(pageid) ON DELETE CASCADE,
            sort INTEGER NOT NULL,
            heading TEXT NOT NULL,
            level INTEGER NOT NULL,
            text TEXT NOT NULL,
            use_for_qa INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (pageid, sort)
        );

        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            disabled INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            nickname TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id),
            nickname TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS post_likes (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, post_id)
        );

        CREATE TABLE IF NOT EXISTS post_saves (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, post_id)
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL REFERENCES users(id),
            recipient_id INTEGER NOT NULL REFERENCES users(id),
            body TEXT NOT NULL,
            post_id INTEGER REFERENCES posts(id),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender_id, id);
        CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient_id, id);

        CREATE TABLE IF NOT EXISTS notice_reads (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            read_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS like_reads (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            read_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ask_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT '',
            helpful INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ask_cache (
            key TEXT PRIMARY KEY,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ask_cache_question ON ask_cache(question);

        CREATE TABLE IF NOT EXISTS rate_hits (
            scope TEXT NOT NULL,
            who TEXT NOT NULL,
            at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS rate_hits_who ON rate_hits(scope, who, at);
        CREATE INDEX IF NOT EXISTS rate_hits_at ON rate_hits(at);

        CREATE TABLE IF NOT EXISTS email_codes (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            purpose TEXT NOT NULL,
            email TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            expires REAL NOT NULL,
            tries INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, purpose)
        );

        CREATE TABLE IF NOT EXISTS blocks (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            blocked_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, blocked_id)
        );

        -- body 是举报那一刻的内容，对方事后删掉也还能处理。
        CREATE TABLE IF NOT EXISTS admin_notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            line TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS admin_notices_user ON admin_notices(user_id);

        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL REFERENCES users(id),
            kind TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            target_user_id INTEGER REFERENCES users(id),
            post_id INTEGER,
            body TEXT NOT NULL,
            reason TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            result TEXT NOT NULL DEFAULT '',
            handled_by INTEGER REFERENCES users(id),
            handled_at TEXT,
            UNIQUE (reporter_id, kind, target_id)
        );
        """
    )
    wiki_cols = [row[1] for row in conn.execute("PRAGMA table_info(wiki_pages)")]
    if "display_title" not in wiki_cols:
        conn.execute("ALTER TABLE wiki_pages ADD COLUMN display_title TEXT")
    if "category" not in wiki_cols:
        conn.execute("ALTER TABLE wiki_pages ADD COLUMN category TEXT")
    if "html" not in wiki_cols:
        conn.execute("ALTER TABLE wiki_pages ADD COLUMN html TEXT")
    # 每次提问都要看一遍全部页面名。有了这个索引就不用翻正文，快很多。
    conn.execute("CREATE INDEX IF NOT EXISTS wiki_names ON wiki_pages(title, display_title, url)")
    user_cols = [row[1] for row in conn.execute("PRAGMA table_info(users)")]
    if "avatar" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT DEFAULT 'farmer'")
    if "recovery_hash" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN recovery_hash TEXT")
    user_cols = [row[1] for row in conn.execute("PRAGMA table_info(users)")]
    if "role" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
    if "disabled" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE users SET role='user' WHERE role IS NULL OR role=''")
    conn.execute("UPDATE users SET disabled=0 WHERE disabled IS NULL")
    if "recovery_ok" not in user_cols:
        # 1 表示安全口令是按现在的长度要求设的；老账号为 0，页面上会提醒更换。
        conn.execute("ALTER TABLE users ADD COLUMN recovery_ok INTEGER NOT NULL DEFAULT 0")
    if "muted_until" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN muted_until TEXT NOT NULL DEFAULT ''")
    if "email" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email)")
    if "login_version" not in user_cols:
        # 改密码时加 1，其他设备上的登录就失效。
        conn.execute("ALTER TABLE users ADD COLUMN login_version INTEGER NOT NULL DEFAULT 0")
    post_cols = [row[1] for row in conn.execute("PRAGMA table_info(posts)")]
    if "user_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN user_id INTEGER")
    if "pending" not in post_cols:
        # 1 表示等管理员审核，只有作者和管理员看得到。
        conn.execute("ALTER TABLE posts ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
    comment_cols = [row[1] for row in conn.execute("PRAGMA table_info(comments)")]
    if "user_id" not in comment_cols:
        conn.execute("ALTER TABLE comments ADD COLUMN user_id INTEGER")
    if "parent_id" not in comment_cols:
        conn.execute("ALTER TABLE comments ADD COLUMN parent_id INTEGER")
    if "pending" not in comment_cols:
        conn.execute("ALTER TABLE comments ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
    message_cols = [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
    if "seen" not in message_cols:
        conn.execute("ALTER TABLE messages ADD COLUMN seen INTEGER NOT NULL DEFAULT 1")
    conn.commit()
    conn.close()
    from .wiki_structure import ensure_wiki_structure

    ensure_wiki_structure()
