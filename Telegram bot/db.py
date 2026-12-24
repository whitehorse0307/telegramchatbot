import json
import sqlite3
import time
from pathlib import Path

_conn = sqlite3.connect(Path(__file__).with_name("bot.db"), check_same_thread=False)
_conn.row_factory = sqlite3.Row

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,              -- admin | editor
    name TEXT
);
CREATE TABLE IF NOT EXISTS channels (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    username TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id INTEGER NOT NULL,
    src_chat_id INTEGER NOT NULL,
    src_message_id INTEGER NOT NULL,
    has_media INTEGER NOT NULL DEFAULT 0,
    preview TEXT,
    buttons TEXT,                    -- JSON: [[{"text": ..., "url": ...}]]
    targets TEXT,                    -- JSON: [chat_id, ...]
    schedule_at REAL,
    delete_after INTEGER,            -- seconds
    status TEXT NOT NULL DEFAULT 'draft',  -- draft | pending | scheduled | published | failed | rejected | cancelled
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    draft_id INTEGER,
    has_media INTEGER NOT NULL DEFAULT 0,
    preview TEXT,
    buttons TEXT,
    posted_at REAL NOT NULL,
    delete_at REAL,
    deleted INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    run_at REAL,
    daily_time TEXT,                 -- "HH:MM" for repeating reminders
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS member_events (
    chat_id INTEGER NOT NULL,
    user_id INTEGER,
    kind TEXT NOT NULL,              -- join | leave | request | approved | declined
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS member_snapshots (
    chat_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    chat_id INTEGER PRIMARY KEY,     -- channel/group the reposter copies from
    title TEXT,
    username TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    reposted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS promo_groups (
    chat_id INTEGER PRIMARY KEY,     -- group your account posts the article to
    title TEXT,
    username TEXT,
    last_sent REAL
);
CREATE TABLE IF NOT EXISTS replacements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    find TEXT NOT NULL,
    repl TEXT NOT NULL
);
"""

_JSON_FIELDS = ("buttons", "targets")


def init():
    _conn.executescript(SCHEMA)
    _conn.commit()


def _exec(sql, params=()):
    cur = _conn.execute(sql, params)
    _conn.commit()
    return cur


def _one(sql, params=()):
    return _conn.execute(sql, params).fetchone()


def _all(sql, params=()):
    return _conn.execute(sql, params).fetchall()


def _to_dict(row):
    if row is None:
        return None
    d = dict(row)
    for key in _JSON_FIELDS:
        if key in d:
            d[key] = json.loads(d[key]) if d[key] else ([] if key == "targets" else None)
    return d


def _encode(fields):
    return {k: (json.dumps(v) if k in _JSON_FIELDS and v is not None else v) for k, v in fields.items()}


# ---- admins -----------------------------------------------------------------

def get_role(user_id):
    row = _one("SELECT role FROM admins WHERE user_id = ?", (user_id,))
    return row["role"] if row else None


def set_admin(user_id, role, name=None):
    _exec(
        "INSERT INTO admins (user_id, role, name) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET role = excluded.role, name = COALESCE(excluded.name, admins.name)",
        (user_id, role, name),
    )


def remove_admin(user_id):
    return _exec("DELETE FROM admins WHERE user_id = ?", (user_id,)).rowcount


def list_admins():
    return [dict(r) for r in _all("SELECT * FROM admins ORDER BY role, user_id")]


# ---- channels ---------------------------------------------------------------

def add_channel(chat_id, title, username=None):
    _exec(
        "INSERT INTO channels (chat_id, title, username) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, username = excluded.username",
        (chat_id, title, username),
    )


def remove_channel(chat_id):
    return _exec("DELETE FROM channels WHERE chat_id = ?", (chat_id,)).rowcount


def list_channels():
    return [dict(r) for r in _all("SELECT * FROM channels ORDER BY title")]


def channel_ids():
    return {r["chat_id"] for r in _all("SELECT chat_id FROM channels")}


def get_channel(chat_id):
    row = _one("SELECT * FROM channels WHERE chat_id = ?", (chat_id,))
    return dict(row) if row else None


def channel_title(chat_id):
    ch = get_channel(chat_id)
    return ch["title"] if ch else str(chat_id)


# ---- settings ---------------------------------------------------------------

def get_setting(key, default=None):
    row = _one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(key, value):
    if value is None:
        _exec("DELETE FROM settings WHERE key = ?", (key,))
    else:
        _exec(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# ---- drafts -----------------------------------------------------------------

def create_draft(author_id, src_chat_id, src_message_id, has_media, preview, targets):
    return _exec(
        "INSERT INTO drafts (author_id, src_chat_id, src_message_id, has_media, preview, targets, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (author_id, src_chat_id, src_message_id, int(has_media), preview, json.dumps(list(targets)), time.time()),
    ).lastrowid


def get_draft(draft_id):
    return _to_dict(_one("SELECT * FROM drafts WHERE id = ?", (draft_id,)))


def update_draft(draft_id, **fields):
    fields = _encode(fields)
    cols = ", ".join(f"{k} = ?" for k in fields)
    _exec(f"UPDATE drafts SET {cols} WHERE id = ?", (*fields.values(), draft_id))


def drafts_by_status(status):
    return [_to_dict(r) for r in _all("SELECT * FROM drafts WHERE status = ? ORDER BY schedule_at, id", (status,))]


# ---- posts ------------------------------------------------------------------

def add_post(chat_id, message_id, has_media, preview, buttons=None, draft_id=None, delete_at=None):
    _exec(
        "INSERT OR IGNORE INTO posts (chat_id, message_id, draft_id, has_media, preview, buttons, posted_at, delete_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (chat_id, message_id, draft_id, int(has_media), preview,
         json.dumps(buttons) if buttons else None, time.time(), delete_at),
    )
    return _one("SELECT id FROM posts WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))["id"]


def get_post(post_id):
    return _to_dict(_one("SELECT * FROM posts WHERE id = ?", (post_id,)))


def update_post(post_id, **fields):
    fields = _encode(fields)
    cols = ", ".join(f"{k} = ?" for k in fields)
    _exec(f"UPDATE posts SET {cols} WHERE id = ?", (*fields.values(), post_id))


def recent_posts(limit=10):
    return [_to_dict(r) for r in _all(
        "SELECT * FROM posts WHERE deleted = 0 ORDER BY posted_at DESC LIMIT ?", (limit,))]


def pending_deletions():
    return [_to_dict(r) for r in _all("SELECT * FROM posts WHERE delete_at IS NOT NULL AND deleted = 0")]


def count_posts(chat_id, since):
    return _one("SELECT COUNT(*) AS n FROM posts WHERE chat_id = ? AND posted_at >= ?", (chat_id, since))["n"]


# ---- reminders --------------------------------------------------------------

def add_reminder(user_id, text, run_at=None, daily_time=None):
    return _exec(
        "INSERT INTO reminders (user_id, text, run_at, daily_time) VALUES (?, ?, ?, ?)",
        (user_id, text, run_at, daily_time),
    ).lastrowid


def get_reminder(reminder_id):
    row = _one("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
    return dict(row) if row else None


def list_reminders(user_id):
    return [dict(r) for r in _all(
        "SELECT * FROM reminders WHERE user_id = ? AND active = 1 ORDER BY id", (user_id,))]


def active_reminders():
    return [dict(r) for r in _all("SELECT * FROM reminders WHERE active = 1")]


def deactivate_reminder(reminder_id):
    _exec("UPDATE reminders SET active = 0 WHERE id = ?", (reminder_id,))


# ---- member stats -----------------------------------------------------------

def log_event(chat_id, user_id, kind):
    _exec("INSERT INTO member_events (chat_id, user_id, kind, at) VALUES (?, ?, ?, ?)",
          (chat_id, user_id, kind, time.time()))


def count_events(chat_id, kind, since):
    return _one("SELECT COUNT(*) AS n FROM member_events WHERE chat_id = ? AND kind = ? AND at >= ?",
                (chat_id, kind, since))["n"]


def add_snapshot(chat_id, count):
    _exec("INSERT INTO member_snapshots (chat_id, count, at) VALUES (?, ?, ?)", (chat_id, count, time.time()))


def snapshot_at_or_before(chat_id, ts):
    row = _one("SELECT * FROM member_snapshots WHERE chat_id = ? AND at <= ? ORDER BY at DESC LIMIT 1",
               (chat_id, ts))
    return dict(row) if row else None


# ---- reposter ---------------------------------------------------------------

def add_source(chat_id, title, username=None):
    _exec(
        "INSERT INTO sources (chat_id, title, username) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, username = excluded.username, enabled = 1",
        (chat_id, title, username),
    )


def remove_source(chat_id):
    return _exec("DELETE FROM sources WHERE chat_id = ?", (chat_id,)).rowcount


def get_source(chat_id):
    row = _one("SELECT * FROM sources WHERE chat_id = ?", (chat_id,))
    return dict(row) if row else None


def list_sources():
    return [dict(r) for r in _all("SELECT * FROM sources ORDER BY title")]


def set_source_enabled(chat_id, enabled):
    _exec("UPDATE sources SET enabled = ? WHERE chat_id = ?", (int(enabled), chat_id))


def count_repost(chat_id):
    _exec("UPDATE sources SET reposted = reposted + 1 WHERE chat_id = ?", (chat_id,))


def add_promo_group(chat_id, title, username=None):
    _exec(
        "INSERT INTO promo_groups (chat_id, title, username) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, username = excluded.username",
        (chat_id, title, username),
    )


def remove_promo_group(chat_id):
    return _exec("DELETE FROM promo_groups WHERE chat_id = ?", (chat_id,)).rowcount


def list_promo_groups():
    return [dict(r) for r in _all("SELECT * FROM promo_groups ORDER BY title")]


def mark_promo_sent(chat_id):
    _exec("UPDATE promo_groups SET last_sent = ? WHERE chat_id = ?", (time.time(), chat_id))


def add_replacement(find, repl):
    return _exec("INSERT INTO replacements (find, repl) VALUES (?, ?)", (find, repl)).lastrowid


def remove_replacement(rep_id):
    return _exec("DELETE FROM replacements WHERE id = ?", (rep_id,)).rowcount


def list_replacements():
    return [dict(r) for r in _all("SELECT * FROM replacements ORDER BY id")]
