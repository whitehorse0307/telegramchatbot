import logging
import re
from datetime import datetime, timedelta
from functools import wraps

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

import config
import db

log = logging.getLogger(__name__)

RANK = {"editor": 1, "admin": 2, "owner": 3}
MEDIA_KINDS = ("photo", "video", "animation", "document", "audio", "voice")


# ---- permissions ------------------------------------------------------------

def role_of(user_id):
    if user_id == config.OWNER_ID:
        return "owner"
    return db.get_role(user_id)


def has_role(user_id, needed):
    role = role_of(user_id)
    return role is not None and RANK[role] >= RANK[needed]


def approver_ids():
    ids = {config.OWNER_ID}
    ids.update(a["user_id"] for a in db.list_admins() if a["role"] == "admin")
    return ids


def require(needed):
    """Only let users with at least the `needed` role run the handler."""
    def deco(func):
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            user = update.effective_user
            if user is None or not has_role(user.id, needed):
                if update.callback_query:
                    await update.callback_query.answer("⛔ Not allowed.", show_alert=True)
                elif update.effective_message:
                    await update.effective_message.reply_text("⛔ You are not allowed to use this.")
                return
            return await func(update, context)
        return wrapper
    return deco


async def notify_approvers(bot, text, **kwargs):
    for uid in approver_ids():
        try:
            await bot.send_message(uid, text, parse_mode=ParseMode.HTML, **kwargs)
        except TelegramError as e:
            log.warning("Could not notify %s: %s", uid, e)


# ---- time -------------------------------------------------------------------

_DURATION_PART = re.compile(r"(\d+)\s*([dhm])")
_UNITS = {"d": 86400, "h": 3600, "m": 60}


def parse_duration(text):
    """'30m', '2h', '1d', '1h30m' -> seconds (None if invalid)."""
    text = text.strip().lower().lstrip("+")
    if not re.fullmatch(r"(\s*\d+\s*[dhm])+\s*", text):
        return None
    total = sum(int(n) * _UNITS[u] for n, u in _DURATION_PART.findall(text))
    return total or None


def parse_when(text, now=None):
    """'+30m', '18:00' (next occurrence), '2026-12-20 18:00' -> aware datetime (None if invalid)."""
    now = now or datetime.now(config.TZ)
    text = " ".join(text.split())
    if text.startswith("+"):
        secs = parse_duration(text)
        return now + timedelta(seconds=secs) if secs else None
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=config.TZ)
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m:
        hour, minute = int(m[1]), int(m[2])
        if hour > 23 or minute > 59:
            return None
        dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return dt if dt > now else dt + timedelta(days=1)
    return None


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, config.TZ).strftime("%Y-%m-%d %H:%M")


def fmt_duration(secs):
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            parts.append(f"{secs // size}{unit}")
            secs %= size
    return " ".join(parts) or "0m"


WHEN_HELP = (
    "Formats:\n"
    "• <code>+30m</code>, <code>+2h</code>, <code>+1d</code> — from now\n"
    "• <code>18:00</code> — next time it's 18:00\n"
    "• <code>2026-12-20 18:00</code> — exact date and time"
)


# ---- buttons ----------------------------------------------------------------

BUTTONS_HELP = (
    "Send buttons, one row per line, in this format:\n"
    "<code>Text - https://link</code>\n\n"
    "Several buttons in one row: separate with <code>|</code>\n"
    "<code>Website - https://example.com | Chat - https://t.me/mychat</code>"
)


def parse_buttons(text):
    rows = []
    for line in text.strip().splitlines():
        if not line.strip():
            continue
        row = []
        for part in line.split("|"):
            if " - " not in part:
                raise ValueError(f"Missing ' - ' in: {part.strip()}")
            label, url = (s.strip() for s in part.rsplit(" - ", 1))
            if url.startswith("t.me/"):
                url = "https://" + url
            if not label or not re.match(r"^(https?://|tg://)\S+$", url):
                raise ValueError(f"Bad button: {part.strip()}")
            row.append({"text": label, "url": url})
        rows.append(row)
    if not rows:
        raise ValueError("No buttons found.")
    return rows


def build_markup(buttons):
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(b["text"], url=b["url"]) for b in row] for row in buttons]
    )


def markup_to_buttons(markup):
    if not markup:
        return None
    rows = [[{"text": b.text, "url": b.url} for b in row if b.url] for row in markup.inline_keyboard]
    rows = [r for r in rows if r]
    return rows or None


# ---- messages ---------------------------------------------------------------

def has_media(msg):
    return any(getattr(msg, kind, None) for kind in MEDIA_KINDS)


def message_preview(msg, limit=40):
    text = msg.text or msg.caption or ""
    if not text:
        for kind in (*MEDIA_KINDS, "video_note", "sticker", "poll"):
            if getattr(msg, kind, None):
                return f"[{kind}]"
        return "[message]"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def post_link(chat_id, message_id):
    ch = db.get_channel(chat_id)
    if ch and ch.get("username"):
        return f"https://t.me/{ch['username']}/{message_id}"
    return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{message_id}"


async def safe_edit(query, text, markup=None):
    """Edit a callback message, ignoring Telegram's 'message is not modified' error."""
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise
