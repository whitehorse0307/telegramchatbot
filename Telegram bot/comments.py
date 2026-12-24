"""Instant notifications for comments in the channels' linked discussion groups."""
import html
import time

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import db
from utils import has_role, message_preview, notify_approvers, require, safe_edit

_linked = {"at": 0.0, "groups": {}}  # discussion group id -> channel id


async def linked_groups(bot):
    if time.time() - _linked["at"] > 600:
        groups = {}
        for c in db.list_channels():
            try:
                chat = await bot.get_chat(c["chat_id"])
            except TelegramError:
                continue
            if chat.linked_chat_id:
                groups[chat.linked_chat_id] = c["chat_id"]
        _linked.update(at=time.time(), groups=groups)
    return _linked["groups"]


def _comment_link(msg):
    if msg.chat.username:
        return f"https://t.me/{msg.chat.username}/{msg.message_id}"
    link = f"https://t.me/c/{str(msg.chat.id).removeprefix('-100')}/{msg.message_id}"
    return link + (f"?thread={msg.message_thread_id}" if msg.message_thread_id else "")


async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None or msg.is_automatic_forward or msg.sender_chat or not msg.from_user:
        return  # channel posts mirrored into the group, or messages sent as a channel/anonymous admin
    if db.get_setting("comment_alerts", "on") != "on":
        return
    groups = await linked_groups(context.bot)
    channel_id = groups.get(msg.chat.id)
    if channel_id is None or has_role(msg.from_user.id, "admin"):
        return

    parent = msg.reply_to_message
    if parent and parent.is_automatic_forward:
        context_line = f"on post: <i>{html.escape(message_preview(parent, 60))}</i>"
    elif parent and parent.from_user:
        context_line = f"replying to {html.escape(parent.from_user.first_name)}"
    else:
        context_line = "in the discussion group"

    user = msg.from_user
    username = f" @{user.username}" if user.username else ""
    gid, mid = msg.chat.id, msg.message_id
    markup = InlineKeyboardMarkup([
        [Btn("↩️ Reply", callback_data=f"cm:re:{gid}:{mid}"),
         Btn("🔗 Open", url=_comment_link(msg))],
        [Btn("🗑 Delete", callback_data=f"cm:del:{gid}:{mid}"),
         Btn("🚫 Ban user", callback_data=f"cm:ban:{gid}:{mid}:{user.id}")],
    ])
    await notify_approvers(
        context.bot,
        f"💬 <b>New comment</b> in {html.escape(db.channel_title(channel_id))}\n"
        f"From {user.mention_html()}{username} {context_line}\n\n"
        f"{html.escape(message_preview(msg, 800))}",
        reply_markup=markup,
    )


@require("admin")
async def on_comment_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    action, gid, mid = parts[1], int(parts[2]), int(parts[3])
    by = html.escape(q.from_user.first_name)

    if action == "re":
        context.user_data["await"] = {"kind": "c_reply", "gid": gid, "mid": mid}
        await q.answer()
        await q.message.reply_text("Send your reply (it will be posted by the bot under the comment).\n/cancel to stop.")
        return
    try:
        if action == "del":
            await context.bot.delete_message(gid, mid)
            result = f"🗑 Deleted by {by}"
        else:
            await context.bot.ban_chat_member(gid, int(parts[4]))
            try:
                await context.bot.delete_message(gid, mid)
            except TelegramError:
                pass
            result = f"🚫 User banned and comment deleted by {by}"
    except TelegramError as e:
        await q.answer(f"Failed: {e.message}. Is the bot an admin of the discussion group?", show_alert=True)
        return
    await q.answer("Done.")
    await safe_edit(q, q.message.text_html + f"\n\n{result}")


async def _await_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, pending):
    msg = update.effective_message
    try:
        await context.bot.copy_message(pending["gid"], msg.chat_id, msg.message_id,
                                       reply_to_message_id=pending["mid"])
    except TelegramError as e:
        await msg.reply_text(f"❌ Reply failed: {e.message}")
        return
    context.user_data.pop("await", None)
    await msg.reply_text("✅ Reply posted.")


AWAIT_HANDLERS = {"c_reply": _await_reply}


@require("admin")
async def cmd_comments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0].lower() if context.args else ""
    if arg in ("on", "off"):
        db.set_setting("comment_alerts", arg)
        await update.message.reply_text(f"💬 Comment alerts {'enabled' if arg == 'on' else 'disabled'}.")
        return
    _linked["at"] = 0
    groups = await linked_groups(context.bot)
    lines = [f"💬 Comment alerts: <b>{db.get_setting('comment_alerts', 'on')}</b>  "
             "(<code>/comments on</code> / <code>/comments off</code>)", ""]
    for c in db.list_channels():
        gid = next((g for g, ch in groups.items() if ch == c["chat_id"]), None)
        if not gid:
            lines.append(f"• {html.escape(c['title'] or '')}: ⚠️ comments not enabled "
                         "(Channel settings → Discussion → add a group)")
            continue
        try:
            me = await context.bot.get_chat_member(gid, context.bot.id)
            ok = me.status == "administrator"
        except TelegramError:
            ok = False
        lines.append(f"• {html.escape(c['title'] or '')}: "
                     + ("✅ watching comments" if ok else "⚠️ make the bot an <b>admin</b> of the discussion group"))
    await update.message.reply_html("\n".join(lines))
