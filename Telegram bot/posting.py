"""Drafts: compose in private chat -> pick channels/buttons/schedule/auto-delete -> publish or send for approval."""
import asyncio
import html
import logging
import time
from datetime import datetime

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import db
from channel_events import backup_message
from utils import (BUTTONS_HELP, WHEN_HELP, approver_ids, build_markup, fmt_duration, fmt_ts, has_media,
                   has_role, message_preview, parse_buttons, parse_duration, parse_when, require, safe_edit)

log = logging.getLogger(__name__)


# ---- panel ------------------------------------------------------------------

def panel_text(d):
    names = ", ".join(html.escape(db.channel_title(c)) for c in d["targets"]) or "⚠️ none selected"
    buttons = sum(len(r) for r in d["buttons"]) if d["buttons"] else "none"
    when = fmt_ts(d["schedule_at"]) if d["schedule_at"] else "immediately"
    autodel = f"after {fmt_duration(d['delete_after'])}" if d["delete_after"] else "off"
    return (
        f"📝 <b>Draft #{d['id']}</b>\n"
        f"📢 Channels: {names}\n"
        f"🔘 Buttons: {buttons}\n"
        f"⏰ Publish: {when}\n"
        f"⌛ Auto-delete: {autodel}"
    )


def panel_markup(d, user_id):
    i = d["id"]
    rows = [
        [Btn("📢 Channels", callback_data=f"d:ch:{i}"), Btn("👁 Preview", callback_data=f"d:pv:{i}")],
        [Btn("🔘 Set buttons", callback_data=f"d:bt:{i}")]
        + ([Btn("🧹 Clear buttons", callback_data=f"d:bc:{i}")] if d["buttons"] else []),
        [Btn("⏰ Schedule", callback_data=f"d:sc:{i}")]
        + ([Btn("⚡ Post immediately", callback_data=f"d:sn:{i}")] if d["schedule_at"] else []),
        [Btn("⌛ Auto-delete", callback_data=f"d:ad:{i}")]
        + ([Btn("♾ Keep forever", callback_data=f"d:an:{i}")] if d["delete_after"] else []),
    ]
    if has_role(user_id, "admin"):
        label = "✅ Confirm schedule" if d["schedule_at"] else "🚀 Publish now"
        rows.append([Btn(label, callback_data=f"d:pub:{i}")])
    else:
        rows.append([Btn("📨 Submit for approval", callback_data=f"d:sub:{i}")])
    rows.append([Btn("🗑 Discard", callback_data=f"d:x:{i}")])
    return InlineKeyboardMarkup(rows)


def channels_markup(d):
    i = d["id"]
    rows = [
        [Btn(("✅ " if c["chat_id"] in d["targets"] else "⬜ ") + c["title"],
             callback_data=f"d:tg:{i}:{c['chat_id']}")]
        for c in db.list_channels()
    ]
    rows.append([Btn("☑️ All / none", callback_data=f"d:all:{i}"), Btn("⬅️ Back", callback_data=f"d:back:{i}")])
    return InlineKeyboardMarkup(rows)


async def send_panel(message, draft_id, user_id):
    d = db.get_draft(draft_id)
    await message.reply_html(panel_text(d), reply_markup=panel_markup(d, user_id))


# ---- new draft --------------------------------------------------------------

async def new_draft(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if msg.media_group_id:
        if context.chat_data.get("album_warned") != msg.media_group_id:
            context.chat_data["album_warned"] = msg.media_group_id
            await msg.reply_text("ℹ️ Albums aren't supported as one post — each photo becomes its own draft.")
    channels = [c["chat_id"] for c in db.list_channels()]
    draft_id = db.create_draft(
        author_id=update.effective_user.id,
        src_chat_id=msg.chat_id,
        src_message_id=msg.message_id,
        has_media=has_media(msg),
        preview=message_preview(msg),
        targets=channels,
    )
    if not channels:
        await msg.reply_text("⚠️ No channels connected yet. Make the bot an admin in your channel, "
                             "or use /addchannel.")
    await send_panel(msg, draft_id, update.effective_user.id)


# ---- publishing -------------------------------------------------------------

async def publish_draft(context: ContextTypes.DEFAULT_TYPE, d):
    """Copy the draft to every target channel. Returns (any_success, report_html)."""
    bot = context.bot
    markup = build_markup(d["buttons"])
    delete_at = time.time() + d["delete_after"] if d["delete_after"] else None
    ok, failed = [], []

    for chat_id in d["targets"]:
        title = html.escape(db.channel_title(chat_id))
        try:
            sent = await bot.copy_message(chat_id, d["src_chat_id"], d["src_message_id"], reply_markup=markup)
        except TelegramError as e:
            failed.append(f"• {title}: {html.escape(e.message)}")
            continue
        post_id = db.add_post(chat_id, sent.message_id, d["has_media"], d["preview"],
                              buttons=d["buttons"], draft_id=d["id"], delete_at=delete_at)
        if delete_at:
            schedule_post_deletion(context.job_queue, post_id, delete_at)
        await backup_message(bot, chat_id, sent.message_id)
        ok.append(title)
        await asyncio.sleep(0.1)  # stay well under Telegram's rate limits when broadcasting

    lines = []
    if ok:
        db.update_draft(d["id"], status="published")
        lines.append("✅ Published to: " + ", ".join(ok))
        if delete_at:
            lines.append(f"⌛ Auto-delete at {fmt_ts(delete_at)}")
    if failed:
        lines.append("⚠️ Failed:\n" + "\n".join(failed))
    return bool(ok), "\n".join(lines)


def schedule_draft_job(job_queue, d):
    when = max(d["schedule_at"], time.time() + 2)
    job_queue.run_once(_scheduled_publish_job, when=datetime.fromtimestamp(when, config.TZ),
                       data=d["id"], name=f"draft:{d['id']}")


def cancel_draft_job(job_queue, draft_id):
    for job in job_queue.get_jobs_by_name(f"draft:{draft_id}"):
        job.schedule_removal()


async def _scheduled_publish_job(context: ContextTypes.DEFAULT_TYPE):
    d = db.get_draft(context.job.data)
    if not d or d["status"] != "scheduled":
        return
    ok, report = await publish_draft(context, d)
    if not ok:
        db.update_draft(d["id"], status="failed")
    try:
        await context.bot.send_message(d["author_id"], f"⏰ Scheduled draft #{d['id']}:\n{report}",
                                       parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


def schedule_post_deletion(job_queue, post_id, delete_at):
    when = max(delete_at, time.time() + 2)
    job_queue.run_once(_delete_post_job, when=datetime.fromtimestamp(when, config.TZ),
                       data=post_id, name=f"del:{post_id}")


async def _delete_post_job(context: ContextTypes.DEFAULT_TYPE):
    p = db.get_post(context.job.data)
    if not p or p["deleted"]:
        return
    try:
        await context.bot.delete_message(p["chat_id"], p["message_id"])
    except TelegramError as e:
        log.warning("Auto-delete of post %s failed: %s", p["id"], e)
        for uid in approver_ids():
            try:
                await context.bot.send_message(uid, f"⚠️ Auto-delete of post #{p['id']} failed: {e.message}")
            except TelegramError:
                pass
    db.update_post(p["id"], deleted=1)


def restore_jobs(job_queue):
    for d in db.drafts_by_status("scheduled"):
        schedule_draft_job(job_queue, d)
    for p in db.pending_deletions():
        schedule_post_deletion(job_queue, p["id"], p["delete_at"])


# ---- draft panel callbacks --------------------------------------------------

async def on_draft_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    action, draft_id = parts[1], int(parts[2])
    user_id = q.from_user.id
    d = db.get_draft(draft_id)

    if not d:
        await q.answer("Draft not found.", show_alert=True)
        return
    if not has_role(user_id, "editor") or (d["author_id"] != user_id and not has_role(user_id, "admin")):
        await q.answer("⛔ Not allowed.", show_alert=True)
        return
    if d["status"] != "draft" and action != "pv":
        await q.answer(f"This draft is already {d['status']}.", show_alert=True)
        return

    async def refresh(text_prefix=""):
        fresh = db.get_draft(draft_id)
        await safe_edit(q, text_prefix + panel_text(fresh), panel_markup(fresh, user_id))

    if action == "ch":
        if not db.list_channels():
            await q.answer("No channels connected. Make the bot admin in a channel or use /addchannel.",
                           show_alert=True)
            return
        await q.answer()
        await q.edit_message_reply_markup(channels_markup(d))

    elif action == "tg":
        chat_id = int(parts[3])
        targets = [c for c in d["targets"] if c != chat_id] if chat_id in d["targets"] else d["targets"] + [chat_id]
        db.update_draft(draft_id, targets=targets)
        await q.answer()
        await q.edit_message_reply_markup(channels_markup(db.get_draft(draft_id)))

    elif action == "all":
        every = [c["chat_id"] for c in db.list_channels()]
        db.update_draft(draft_id, targets=[] if set(d["targets"]) == set(every) else every)
        await q.answer()
        await q.edit_message_reply_markup(channels_markup(db.get_draft(draft_id)))

    elif action == "back":
        await q.answer()
        await refresh()

    elif action == "pv":
        await q.answer()
        try:
            await context.bot.copy_message(user_id, d["src_chat_id"], d["src_message_id"],
                                           reply_markup=build_markup(d["buttons"]))
        except TelegramError as e:
            await q.message.reply_text(f"⚠️ Preview failed: {e.message}")

    elif action in ("bt", "sc", "ad"):
        kind, prompt = {
            "bt": ("d_buttons", BUTTONS_HELP),
            "sc": ("d_schedule", "When should it be published?\n\n" + WHEN_HELP),
            "ad": ("d_autodel", "Delete the post how long after publishing?\n"
                                "e.g. <code>30m</code>, <code>24h</code>, <code>7d</code>"),
        }[action]
        context.user_data["await"] = {"kind": kind, "id": draft_id}
        await q.answer()
        await q.message.reply_html(prompt + "\n\n/cancel to stop.")

    elif action == "bc":
        db.update_draft(draft_id, buttons=None)
        await q.answer("Buttons cleared.")
        await refresh()

    elif action == "sn":
        db.update_draft(draft_id, schedule_at=None)
        await q.answer()
        await refresh()

    elif action == "an":
        db.update_draft(draft_id, delete_after=None)
        await q.answer()
        await refresh()

    elif action == "pub":
        if not has_role(user_id, "admin"):
            await q.answer("⛔ Only admins can publish.", show_alert=True)
            return
        if not d["targets"]:
            await q.answer("Select at least one channel.", show_alert=True)
            return
        if d["schedule_at"]:
            if d["schedule_at"] <= time.time():
                await q.answer("The scheduled time has passed. Pick a new time or post immediately.",
                               show_alert=True)
                return
            db.update_draft(draft_id, status="scheduled")
            schedule_draft_job(context.job_queue, db.get_draft(draft_id))
            await q.answer("Scheduled!")
            await safe_edit(q, panel_text(d) + f"\n\n⏰ <b>Scheduled for {fmt_ts(d['schedule_at'])}</b>\n"
                               "Manage with /scheduled")
            return
        await q.answer("Publishing…")
        ok, report = await publish_draft(context, d)
        if ok:
            await safe_edit(q, panel_text(d) + "\n\n" + report)
        else:
            await refresh(report + "\n\n")

    elif action == "sub":
        if not d["targets"]:
            await q.answer("Select at least one channel.", show_alert=True)
            return
        db.update_draft(draft_id, status="pending")
        await q.answer("Sent for approval.")
        await safe_edit(q, panel_text(d) + "\n\n📨 <b>Waiting for admin approval.</b>")
        await _send_for_approval(context, db.get_draft(draft_id), q.from_user)

    elif action == "x":
        db.update_draft(draft_id, status="cancelled")
        await q.answer("Discarded.")
        await safe_edit(q, f"🗑 Draft #{draft_id} discarded.")


# ---- text input for the panel -----------------------------------------------

async def _await_draft_input(update: Update, context: ContextTypes.DEFAULT_TYPE, pending):
    msg = update.effective_message
    d = db.get_draft(pending["id"])
    if not d or d["status"] != "draft":
        context.user_data.pop("await", None)
        await msg.reply_text("That draft is no longer editable.")
        return
    text = msg.text or ""
    if not text:
        await msg.reply_text("Please send text, or /cancel.")
        return

    kind = pending["kind"]
    if kind == "d_buttons":
        try:
            db.update_draft(d["id"], buttons=parse_buttons(text))
        except ValueError as e:
            await msg.reply_html(f"❌ {html.escape(str(e))}\n\n{BUTTONS_HELP}\n\n/cancel to stop.")
            return
    elif kind == "d_schedule":
        when = parse_when(text)
        if not when:
            await msg.reply_html(f"❌ I couldn't read that time.\n\n{WHEN_HELP}")
            return
        if when.timestamp() <= time.time():
            await msg.reply_text("❌ That time is in the past.")
            return
        db.update_draft(d["id"], schedule_at=when.timestamp())
    elif kind == "d_autodel":
        secs = parse_duration(text)
        if not secs:
            await msg.reply_html("❌ Use something like <code>30m</code>, <code>24h</code> or <code>7d</code>.")
            return
        db.update_draft(d["id"], delete_after=secs)

    context.user_data.pop("await", None)
    await send_panel(msg, d["id"], update.effective_user.id)


AWAIT_HANDLERS = {k: _await_draft_input for k in ("d_buttons", "d_schedule", "d_autodel")}


# ---- approval ---------------------------------------------------------------

async def _send_for_approval(context, d, author):
    markup = InlineKeyboardMarkup([[
        Btn("✅ Approve", callback_data=f"a:ok:{d['id']}"),
        Btn("❌ Reject", callback_data=f"a:no:{d['id']}"),
    ]])
    text = f"📨 Approval needed — from {author.mention_html()}\n\n" + panel_text(d)
    for uid in approver_ids():
        try:
            await context.bot.copy_message(uid, d["src_chat_id"], d["src_message_id"],
                                           reply_markup=build_markup(d["buttons"]))
            await context.bot.send_message(uid, text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError as e:
            log.warning("Could not send approval request to %s: %s", uid, e)


@require("admin")
async def on_approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, draft_id = q.data.split(":")
    d = db.get_draft(int(draft_id))
    if not d or d["status"] != "pending":
        await q.answer("Already handled.", show_alert=True)
        await safe_edit(q, q.message.text_html + "\n\n<i>Already handled.</i>")
        return
    by = html.escape(q.from_user.first_name)

    if action == "no":
        db.update_draft(d["id"], status="rejected")
        await q.answer("Rejected.")
        await safe_edit(q, q.message.text_html + f"\n\n❌ Rejected by {by}")
        report = "❌ Rejected."
    elif d["schedule_at"] and d["schedule_at"] > time.time():
        db.update_draft(d["id"], status="scheduled")
        schedule_draft_job(context.job_queue, d)
        await q.answer("Approved and scheduled.")
        report = f"✅ Approved — scheduled for {fmt_ts(d['schedule_at'])}."
        await safe_edit(q, q.message.text_html + f"\n\n{report} ({by})")
    else:
        await q.answer("Publishing…")
        ok, report = await publish_draft(context, d)
        if not ok:
            db.update_draft(d["id"], status="failed")
        await safe_edit(q, q.message.text_html + f"\n\n{report}\n(approved by {by})")

    try:
        await context.bot.send_message(d["author_id"], f"Draft #{d['id']} ({html.escape(d['preview'] or '')}):\n"
                                                       f"{report}", parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


# ---- scheduled list ---------------------------------------------------------

@require("admin")
async def cmd_scheduled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    drafts = db.drafts_by_status("scheduled")
    if not drafts:
        await update.message.reply_text("No scheduled posts.")
        return
    lines, rows = ["⏰ <b>Scheduled posts</b>"], []
    for d in drafts:
        names = ", ".join(html.escape(db.channel_title(c)) for c in d["targets"])
        lines.append(f"\n#{d['id']} · {fmt_ts(d['schedule_at'])} · {names}\n{html.escape(d['preview'] or '')}")
        rows.append([Btn(f"⚡ Post #{d['id']} now", callback_data=f"s:now:{d['id']}"),
                     Btn(f"✖ Cancel #{d['id']}", callback_data=f"s:x:{d['id']}")])
    await update.message.reply_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


@require("admin")
async def on_scheduled_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, draft_id = q.data.split(":")
    d = db.get_draft(int(draft_id))
    if not d or d["status"] != "scheduled":
        await q.answer("Already published or cancelled.", show_alert=True)
        return
    cancel_draft_job(context.job_queue, d["id"])
    if action == "x":
        db.update_draft(d["id"], status="cancelled")
        await q.answer(f"Draft #{d['id']} cancelled.")
        await q.message.reply_text(f"✖ Scheduled post #{d['id']} cancelled.")
    else:
        await q.answer("Publishing…")
        ok, report = await publish_draft(context, d)
        if not ok:
            db.update_draft(d["id"], status="failed")
        await q.message.reply_html(f"#{d['id']}: {report}")
