"""Things that happen in the channels: new posts (backup + tracking), join requests, member changes."""
import html
import logging

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import db
from utils import has_media, has_role, markup_to_buttons, message_preview, notify_approvers, require, safe_edit

log = logging.getLogger(__name__)

IN_CHAT = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER,
           ChatMemberStatus.RESTRICTED}
JOIN_MODES = ("auto", "manual", "off")


# ---- backup -----------------------------------------------------------------

async def backup_message(bot, chat_id, message_id):
    target = config.BACKUP_CHANNEL
    if not target or target == chat_id:
        return
    try:
        await bot.forward_message(target, chat_id, message_id)
    except TelegramError:
        # Forwarding fails when the channel has "Restrict saving content" on; copying still works.
        try:
            await bot.copy_message(target, chat_id, message_id)
        except TelegramError as e:
            log.warning("Backup of %s/%s failed: %s", chat_id, message_id, e)


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Posts made by humans directly in the channel (the bot doesn't receive its own posts)."""
    msg = update.channel_post
    if msg is None or msg.chat_id not in db.channel_ids():
        return
    db.add_post(msg.chat_id, msg.message_id, has_media(msg), message_preview(msg),
                buttons=markup_to_buttons(msg.reply_markup))
    await backup_message(context.bot, msg.chat_id, msg.message_id)


# ---- bot added to / removed from a channel ----------------------------------

async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    chat = change.chat
    if chat.type != "channel" or chat.id == config.BACKUP_CHANNEL:
        return
    new = change.new_chat_member
    who = change.from_user
    title = html.escape(chat.title or str(chat.id))

    if new.status == ChatMemberStatus.ADMINISTRATOR:
        if not has_role(who.id, "admin"):
            await notify_approvers(
                context.bot,
                f"⚠️ {who.mention_html()} made the bot admin in <b>{title}</b> (<code>{chat.id}</code>). "
                f"Ignored because they are not a bot admin. Use /addchannel {chat.id} to connect it anyway.",
            )
            return
        db.add_channel(chat.id, chat.title, chat.username)
        warn = "" if new.can_post_messages else "\n⚠️ Give the bot the <b>Post messages</b> permission."
        await notify_approvers(context.bot, f"✅ Channel <b>{title}</b> connected.{warn}")
    elif new.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) and db.remove_channel(chat.id):
        await notify_approvers(context.bot, f"❌ Bot was removed from <b>{title}</b>. Channel disconnected.")


# ---- subscribers joining / leaving --------------------------------------------

async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.chat_member
    if change.chat.id not in db.channel_ids():
        return
    was_in = change.old_chat_member.status in IN_CHAT
    is_in = change.new_chat_member.status in IN_CHAT
    if was_in != is_in:
        db.log_event(change.chat.id, change.new_chat_member.user.id, "join" if is_in else "leave")


# ---- join requests ----------------------------------------------------------

async def _approve(bot, chat_id, user_id):
    welcome = db.get_setting("welcome")
    if welcome:
        # Telegram only lets the bot DM the user while the request is still open.
        try:
            await bot.send_message(user_id, welcome)
        except TelegramError:
            pass
    await bot.approve_chat_join_request(chat_id, user_id)
    db.log_event(chat_id, user_id, "approved")


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    chat_id, user = req.chat.id, req.from_user
    if chat_id not in db.channel_ids():
        return
    db.log_event(chat_id, user.id, "request")
    mode = db.get_setting("join_mode", "manual")

    if mode == "auto":
        try:
            await _approve(context.bot, chat_id, user.id)
        except TelegramError as e:
            log.warning("Auto-approve failed for %s: %s", user.id, e)
    elif mode == "manual":
        extra = f"\n📝 Bio: {html.escape(req.bio)}" if req.bio else ""
        username = f" @{user.username}" if user.username else ""
        markup = InlineKeyboardMarkup([[
            Btn("✅ Approve", callback_data=f"j:ok:{chat_id}:{user.id}"),
            Btn("❌ Decline", callback_data=f"j:no:{chat_id}:{user.id}"),
        ]])
        await notify_approvers(
            context.bot,
            f"🙋 Join request for <b>{html.escape(req.chat.title or '')}</b>\n"
            f"{user.mention_html()}{username} (<code>{user.id}</code>){extra}",
            reply_markup=markup,
        )


@require("admin")
async def on_join_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, chat_id, user_id = q.data.split(":")
    chat_id, user_id = int(chat_id), int(user_id)
    try:
        if action == "ok":
            await _approve(context.bot, chat_id, user_id)
            result = "✅ Approved"
        else:
            await context.bot.decline_chat_join_request(chat_id, user_id)
            db.log_event(chat_id, user_id, "declined")
            result = "❌ Declined"
    except TelegramError as e:
        await q.answer(f"Could not do that: {e.message}", show_alert=True)
        await safe_edit(q, q.message.text_html + "\n\n⚠️ Already handled or expired.")
        return
    await q.answer(result)
    await safe_edit(q, q.message.text_html + f"\n\n{result} by {html.escape(q.from_user.first_name)}")


@require("admin")
async def cmd_joinmode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or context.args[0].lower() not in JOIN_MODES:
        current = db.get_setting("join_mode", "manual")
        await update.message.reply_html(
            f"Join request mode: <b>{current}</b>\n\n"
            "<code>/joinmode auto</code> — approve everyone instantly\n"
            "<code>/joinmode manual</code> — send each request to admins with Approve/Decline\n"
            "<code>/joinmode off</code> — ignore requests (handle them in Telegram yourself)\n\n"
            "Works for channels with a <b>Request admin approval</b> invite link."
        )
        return
    mode = context.args[0].lower()
    db.set_setting("join_mode", mode)
    await update.message.reply_html(f"✅ Join request mode set to <b>{mode}</b>.")


@require("admin")
async def cmd_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2:
        current = db.get_setting("welcome")
        await update.message.reply_html(
            "Welcome message sent to people whose join request is approved.\n"
            f"Current: {html.escape(current) if current else '<i>off</i>'}\n\n"
            "<code>/welcome Your text here</code> — set it\n<code>/welcome off</code> — disable"
        )
        return
    text = parts[1].strip()
    db.set_setting("welcome", None if text.lower() == "off" else text)
    await update.message.reply_text("✅ Welcome message " + ("disabled." if text.lower() == "off" else "saved."))
