"""Reposter: watches source channels/groups with your user account and copies new posts to your channels."""
import asyncio
import html
import logging
import re
import tempfile
from pathlib import Path

from telethon import TelegramClient, events, utils as tl_utils
from telethon.errors import RPCError
from telethon.tl.types import MessageMediaPoll, MessageMediaWebPage

import config
import db
from utils import approver_ids

log = logging.getLogger(__name__)

SESSION = str(Path(__file__).with_name("userbot"))
client: TelegramClient | None = None
_bot = None


def make_client():
    if not config.API_ID or not config.API_HASH:
        raise SystemExit("Set API_ID and API_HASH in .env first (from https://my.telegram.org).")
    return TelegramClient(SESSION, config.API_ID, config.API_HASH)


def is_running():
    return client is not None and client.is_connected()


async def start(app):
    global client, _bot
    _bot = app.bot
    if not config.API_ID or not config.API_HASH:
        log.info("Reposter off: API_ID / API_HASH not set in .env.")
        return
    if not Path(SESSION + ".session").exists():
        log.warning("Reposter off: run 'python login.py' once to log in your Telegram account.")
        return
    client = make_client()
    client.parse_mode = "html"
    await client.connect()
    if not await client.is_user_authorized():
        log.warning("Reposter off: session expired. Run 'python login.py' again.")
        await client.disconnect()
        client = None
        return
    client.add_event_handler(_on_message, events.NewMessage())
    client.add_event_handler(_on_album, events.Album())
    me = await client.get_me()
    log.info("Reposter running as %s (%s sources).", me.first_name, len(db.list_sources()))


async def stop(app):
    if client:
        await client.disconnect()


# ---- resolving sources ------------------------------------------------------

async def resolve(ref):
    """@username / t.me link / -100 ID / part of a title -> list of (chat_id, title, username)."""
    ref = ref.strip()
    try:
        target = int(ref) if ref.lstrip("-").isdigit() else ref
        entity = await client.get_entity(target)
        return [_describe(entity)]
    except (ValueError, RPCError):
        pass
    needle = ref.lstrip("@").lower()
    found = []
    async for dialog in client.iter_dialogs():
        if (dialog.is_channel or dialog.is_group) and needle in (dialog.name or "").lower():
            found.append(_describe(dialog.entity))
            if len(found) >= 10:
                break
    return found


def _describe(entity):
    title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or "?"
    return tl_utils.get_peer_id(entity), title, getattr(entity, "username", None)


# ---- transforming text ------------------------------------------------------

def transform(text_html):
    for r in db.list_replacements():
        find = html.escape(r["find"], quote=False)
        repl = html.escape(r["repl"], quote=False)
        text_html = re.sub(re.escape(find), lambda _: repl, text_html, flags=re.IGNORECASE)
    footer = db.get_setting("repost_footer")
    if footer:
        text_html = f"{text_html}\n\n{footer}" if text_html.strip() else footer
    return text_html.strip()


# ---- reposting --------------------------------------------------------------

def _source_for(chat_id):
    if db.get_setting("repost_enabled", "on") != "on" or chat_id in db.channel_ids():
        return None
    src = db.get_source(chat_id)
    return src if src and src["enabled"] else None


async def _on_message(event):
    if event.message.grouped_id:
        return  # albums are handled by _on_album
    src = _source_for(event.chat_id)
    if src:
        await _repost(src, [event.message])


async def _on_album(event):
    src = _source_for(event.chat_id)
    if src:
        await _repost(src, list(event.messages))


async def fetch_recent(chat_id, title, limit):
    """Copy the last `limit` posts of a chat to your channels, oldest first. Returns posts copied."""
    messages = [m async for m in client.iter_messages(chat_id, limit=limit) if not m.action]
    messages.reverse()
    groups = []
    for m in messages:
        if m.grouped_id and groups and groups[-1][0].grouped_id == m.grouped_id:
            groups[-1].append(m)
        else:
            groups.append([m])
    src = {"chat_id": chat_id, "title": title}
    copied = 0
    for group in groups:
        if await _repost(src, group):
            copied += 1
        await asyncio.sleep(2)
    return copied


async def _repost(src, messages):
    if any(isinstance(m.media, MessageMediaPoll) for m in messages):
        log.info("Skipped a poll from %s", src["title"])
        return False
    text = next((m.text for m in messages if m.text), "")
    caption = transform(text)
    files = [m for m in messages if m.media and not isinstance(m.media, MessageMediaWebPage)]
    if not files and not caption:
        return False

    targets = [c for c in db.channel_ids() if c != config.BACKUP_CHANNEL]
    sent = False
    for target in targets:
        try:
            await _send(target, messages[0], files, caption)
        except Exception as e:  # noqa: BLE001 - report every failure to the admins
            log.warning("Repost from %s to %s failed: %s", src["title"], target, e)
            await _notify(f"⚠️ Repost from <b>{html.escape(src['title'])}</b> failed: "
                          f"{html.escape(str(e))[:300]}")
            continue
        sent = True
        await asyncio.sleep(1)
    if sent:
        db.count_repost(src["chat_id"])
    return sent


async def _send(target, first, files, caption):
    if not files:
        await client.send_message(target, caption, link_preview=isinstance(first.media, MessageMediaWebPage))
        return
    captions = [caption] + [""] * (len(files) - 1)
    try:
        media = [m.media for m in files]
        await client.send_file(target, media if len(media) > 1 else media[0],
                               caption=captions if len(media) > 1 else caption)
    except RPCError:
        # Sources with "Restrict saving content" block re-sending media directly; download and re-upload.
        with tempfile.TemporaryDirectory() as tmp:
            paths = [await client.download_media(m, file=tmp) for m in files]
            paths = [p for p in paths if p]
            await client.send_file(target, paths if len(paths) > 1 else paths[0],
                                   caption=captions[: len(paths)] if len(paths) > 1 else caption,
                                   supports_streaming=True)


async def send_article(chat_id, text_html, file_path=None):
    await client.send_message(chat_id, text_html or "", file=file_path)


async def _notify(text):
    for uid in approver_ids():
        try:
            await _bot.send_message(uid, text, parse_mode="HTML")
        except Exception:  # noqa: BLE001
            pass
