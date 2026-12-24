"""Group posting: your account posts your article to chosen groups, one group at a time, one round per start."""
import asyncio
import html
import logging
import time
from pathlib import Path

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from telethon.errors import FloodWaitError

import db
import userbot
from repost_admin import NOT_RUNNING
from utils import require, safe_edit

log = logging.getLogger(__name__)

MEDIA_DIR = Path(__file__).with_name("promo_media")
DEFAULT_INTERVAL_MIN = 1
MIN_INTERVAL_MIN = 1
GROUP_COOLDOWN = 180  # a group that got the article within this many seconds is skipped

_round = {"task": None, "progress": ""}


def _interval():
    return int(db.get_setting("promo_interval", DEFAULT_INTERVAL_MIN))


def _article():
    return db.get_setting("promo_text"), db.get_setting("promo_file")


def _is_running():
    return _round["task"] is not None and not _round["task"].done()


def _status_view():
    text, file_path = _article()
    groups = db.list_promo_groups()
    now = time.time()
    cooling = sum(1 for g in groups if g["last_sent"] and now - g["last_sent"] < GROUP_COOLDOWN)
    article = "none — send /article" if not (text or file_path) else (
        ("📎 media + text" if file_path and text else "📎 media" if file_path else "📝 text") + " (/article to change)")
    lines = [
        "📣 <b>Group posting</b>",
        f"Article: {article}",
        f"Groups: {len(groups)} (/addgroup, /promogroups)",
        f"Spacing: {_interval()} min between groups (/promointerval)",
        f"🔁 Auto-repeat: <b>{'on' if _loop_on() else 'off'}</b>"
        + (" — next round starts by itself when one finishes" if _loop_on() else ""),
    ]
    if cooling:
        lines.append(f"⏳ {cooling} group(s) got it in the last hour and will be skipped")
    loop_btn = Btn("🔁 Auto-repeat: turn off" if _loop_on() else "🔁 Auto-repeat: turn on", callback_data="pr:loop")
    if _is_running():
        lines.append(f"\n▶️ <b>Running</b> — {_round['progress']}")
        rows = [[Btn("⏹ Stop", callback_data="pr:stop")], [loop_btn]]
    else:
        rows = [[Btn("▶️ Start round", callback_data="pr:start"), Btn("👁 Preview", callback_data="pr:pv")],
                [loop_btn]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@require("admin")
async def cmd_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = _status_view()
    await update.message.reply_html(text, reply_markup=markup)


@require("admin")
async def cmd_promointerval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0] if context.args else ""
    if not arg.isdigit() or not MIN_INTERVAL_MIN <= int(arg) <= 1440:
        await update.message.reply_html(f"Usage: <code>/promointerval 5</code> — minutes between groups "
                                        f"({MIN_INTERVAL_MIN}–1440). Current: {_interval()} min.")
        return
    db.set_setting("promo_interval", arg)
    await update.message.reply_text(f"✅ {arg} minutes between groups.")


# ---- article ----------------------------------------------------------------

@require("admin")
async def cmd_article(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["await"] = {"kind": "promo_article"}
    await update.message.reply_text("Send the article now: text, or one photo / video / file with a caption. "
                                    "Formatting and links are kept.\n/cancel to stop.")


async def _await_article(update: Update, context: ContextTypes.DEFAULT_TYPE, pending):
    msg = update.effective_message
    if msg.media_group_id:
        await msg.reply_text("Albums aren't supported. Send one photo/video/file with a caption.")
        return
    media = msg.photo[-1] if msg.photo else (msg.video or msg.animation or msg.document)
    if not media and not msg.text:
        await msg.reply_text("Send text, or a photo / video / file with a caption.")
        return

    path = None
    if media:
        try:
            tg_file = await media.get_file()
        except TelegramError as e:
            await msg.reply_text(f"❌ Couldn't download that ({e.message}). Bots can only download files up to 20 MB.")
            return
        suffix = Path(msg.document.file_name).suffix if msg.document and msg.document.file_name else ""
        suffix = suffix or Path(tg_file.file_path or "").suffix or (".jpg" if msg.photo else ".mp4")
        MEDIA_DIR.mkdir(exist_ok=True)
        for old in MEDIA_DIR.glob("article.*"):
            old.unlink(missing_ok=True)
        path = MEDIA_DIR / f"article{suffix}"
        await tg_file.download_to_drive(path)

    db.set_setting("promo_text", (msg.text_html if msg.text else msg.caption_html) or None)
    db.set_setting("promo_file", str(path) if path else None)
    context.user_data.pop("await", None)
    text, markup = _status_view()
    await msg.reply_html("✅ Article saved.\n\n" + text, reply_markup=markup)


AWAIT_HANDLERS = {"promo_article": _await_article}


# ---- groups -----------------------------------------------------------------

@require("admin")
async def cmd_addgroup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = update.message.text.split(None, 1)
    ref = parts[1].strip() if len(parts) > 1 else ""
    if not ref:
        await update.message.reply_html(
            "Usage:\n<code>/addgroup @groupname</code>\n<code>/addgroup https://t.me/groupname</code>\n"
            "<code>/addgroup part of the name</code> (searches groups you've joined)\n\n"
            "Only add groups whose rules allow posts like yours.")
        return
    if not userbot.is_running():
        await update.message.reply_html(NOT_RUNNING)
        return
    ref = ref.removeprefix("https://").removeprefix("http://").removeprefix("t.me/")
    found = [f for f in await userbot.resolve(ref) if f[0] not in db.channel_ids()]
    if not found:
        await update.message.reply_text("❌ Not found. Make sure your account has joined it, then try again.")
        return
    if len(found) == 1:
        db.add_promo_group(*found[0])
        await update.message.reply_html(f"✅ Added <b>{html.escape(found[0][1])}</b> to group posting.")
        return
    context.user_data["promo_candidates"] = {str(c[0]): c for c in found}
    rows = [[Btn(title[:60], callback_data=f"pg:add:{chat_id}")] for chat_id, title, _ in found]
    await update.message.reply_text("Which one?", reply_markup=InlineKeyboardMarkup(rows))


def _groups_view():
    groups = db.list_promo_groups()
    if not groups:
        return "No groups yet. Add one with /addgroup", None
    lines, rows = ["👥 <b>Group posting list</b>"], []
    for g in groups:
        last = time.strftime("%m-%d %H:%M", time.localtime(g["last_sent"])) if g["last_sent"] else "never"
        uname = f" @{g['username']}" if g["username"] else ""
        lines.append(f"• {html.escape(g['title'] or '')}{uname} — last posted: {last}")
        rows.append([Btn(f"✖ Remove {(g['title'] or '')[:30]}", callback_data=f"pg:del:{g['chat_id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@require("admin")
async def cmd_promogroups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = _groups_view()
    await update.message.reply_html(text, reply_markup=markup)


@require("admin")
async def on_group_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, chat_id = q.data.split(":")
    if action == "add":
        cand = context.user_data.get("promo_candidates", {}).get(chat_id)
        if not cand:
            await q.answer("Expired — run /addgroup again.", show_alert=True)
            return
        db.add_promo_group(*cand)
        await q.answer("Added.")
        await q.edit_message_text(f"✅ Added {cand[1]} to group posting.")
        return
    db.remove_promo_group(int(chat_id))
    await q.answer("Removed.")
    text, markup = _groups_view()
    await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


# ---- rounds -----------------------------------------------------------------

async def _say(bot, user_id, text):
    try:
        await bot.send_message(user_id, text, parse_mode="HTML")
    except TelegramError:
        pass


def _loop_on():
    return db.get_setting("promo_loop", "off") == "on"


def _seconds_until_next_due():
    """Wait before the next auto round: at least the group spacing, and until every group is out of cooldown."""
    now = time.time()
    due_times = [(g["last_sent"] or 0) + GROUP_COOLDOWN for g in db.list_promo_groups()]
    if not due_times:
        return None
    return max(_interval() * 60, max(due_times) - now)


async def _run_loop(bot, user_id):
    while True:
        ok = await _run_round(bot, user_id)
        wait = _seconds_until_next_due() if ok and _loop_on() else None
        if wait is None:
            db.set_setting("promo_active", None)
            return
        next_at = time.strftime("%H:%M", time.localtime(time.time() + wait))
        _round["progress"] = f"waiting — next round at {next_at}"
        await _say(bot, user_id, f"🔁 Next round starts at {next_at}.")
        await asyncio.sleep(wait)


def start_loop(application, bot, user_id):
    db.set_setting("promo_active", "on")
    db.set_setting("promo_owner", str(user_id))
    _round["progress"] = "starting"
    _round["task"] = application.create_task(_run_loop(bot, user_id))


def resume(application):
    """After a bot restart, continue an auto-repeating loop that was running."""
    owner = db.get_setting("promo_owner")
    if db.get_setting("promo_active") == "on" and _loop_on() and owner and userbot.is_running():
        log.info("Resuming auto-repeat group posting.")
        start_loop(application, application.bot, int(owner))


async def _run_round(bot, user_id):
    """Post to every due group once. Returns False if Telegram rate-limited the account."""
    text, file_path = _article()
    now = time.time()
    groups = db.list_promo_groups()
    due = [g for g in groups if not g["last_sent"] or now - g["last_sent"] >= GROUP_COOLDOWN]
    skipped = len(groups) - len(due)
    sent = failed = 0
    try:
        for i, g in enumerate(due):
            if i:
                _round["progress"] = f"{i}/{len(due)} done, next in {_interval()} min"
                await asyncio.sleep(_interval() * 60)
            _round["progress"] = f"posting {i + 1}/{len(due)}"
            title = html.escape(g["title"] or str(g["chat_id"]))
            try:
                await userbot.send_article(g["chat_id"], text, file_path)
            except FloodWaitError as e:
                await _say(bot, user_id, f"🛑 Telegram is limiting your account (wait {e.seconds}s). "
                                         "Group posting stopped to protect it.")
                return False
            except Exception as e:  # noqa: BLE001 - one bad group shouldn't stop the round
                failed += 1
                await _say(bot, user_id, f"⚠️ {i + 1}/{len(due)} {title}: {html.escape(str(e))[:200]}")
                continue
            db.mark_promo_sent(g["chat_id"])
            sent += 1
            await _say(bot, user_id, f"✅ {i + 1}/{len(due)} Posted in <b>{title}</b>")
    except asyncio.CancelledError:
        await _say(bot, user_id, f"⏹ Round stopped. Posted in {sent} group(s).")
        raise
    summary = f"🏁 Round finished: posted in {sent}, failed {failed}"
    if skipped:
        summary += f", skipped {skipped} (posted there less than an hour ago)"
    await _say(bot, user_id, summary + ".")
    return True


@require("admin")
async def on_promo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    action = q.data.split(":")[1]
    if not userbot.is_running():
        await q.answer("The reposter account isn't connected.", show_alert=True)
        return
    text, file_path = _article()

    if action == "stop":
        db.set_setting("promo_active", None)
        if _is_running():
            _round["task"].cancel()
        await q.answer("Stopped.")
        status, markup = _status_view()
        await safe_edit(q, status, markup)
        return
    if action == "loop":
        db.set_setting("promo_loop", "off" if _loop_on() else "on")
        await q.answer(f"Auto-repeat {'on' if _loop_on() else 'off'}.")
        status, markup = _status_view()
        await safe_edit(q, status, markup)
        return
    if not (text or file_path):
        await q.answer("Set the article first with /article.", show_alert=True)
        return
    if file_path and not Path(file_path).exists():
        await q.answer("The article's file is missing. Send /article again.", show_alert=True)
        return

    if action == "pv":
        try:
            await userbot.send_article("me", text, file_path)
        except Exception as e:  # noqa: BLE001
            await q.answer(f"Preview failed: {e}", show_alert=True)
            return
        await q.answer("Preview sent to your Saved Messages.", show_alert=True)
        return

    if _is_running():
        await q.answer("A round is already running.", show_alert=True)
        return
    if not db.list_promo_groups():
        await q.answer("Add groups first with /addgroup.", show_alert=True)
        return
    start_loop(context.application, context.bot, q.from_user.id)
    await q.answer("Round started.")
    status, markup = _status_view()
    await q.edit_message_text(status, parse_mode="HTML", reply_markup=markup)
