"""Admins, channels, and editing/deleting published posts."""
import html

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import db
from utils import (BUTTONS_HELP, build_markup, fmt_ts, message_preview, parse_buttons, post_link, require,
                   role_of)

HELP = """🤖 <b>Channel admin bot</b>

<b>Posting</b>
Send me any message (text, photo, video, file…) and I'll turn it into a draft with options for channels, buttons, schedule and auto-delete.
/scheduled — scheduled posts (post now / cancel)
/posts — recent posts (edit / buttons / delete)

<b>Channels</b>
/channels — connected channels
/addchannel <code>@channel</code> or <code>-100…</code> — connect a channel
/removechannel <code>-100…</code> — disconnect
Tip: making the bot an admin of a channel connects it automatically.

<b>Reposter</b> (copies new posts from other channels/groups to yours)
/addsource <code>@channel</code> or name — copy from a channel/group you've joined
/sources — list, pause or remove sources
/fetch <code>@channel 20</code> — copy its last 20 posts now
/replace <code>old =&gt; new</code> — find &amp; replace in reposts
/footer <code>text</code> — add your signature to reposts
/repost on|off — pause everything

<b>Group posting</b> (your account posts your article to groups, one group at a time)
/article — set the article · /addgroup — add a group · /promogroups — list
/promo — status, preview and ▶️ start a round · /promointerval — minutes between groups

<b>Comments</b>
/comments — setup status; new comments are sent to you instantly with Reply / Delete / Ban

<b>Join requests</b>
/joinmode — auto / manual / off
/welcome — message sent to approved users

<b>Team</b>
/admins — list team
/addadmin <code>user_id</code> [admin|editor] — owner only
/removeadmin <code>user_id</code> — owner only
Editors can only submit drafts; admins approve and publish.

<b>Other</b>
/stats — channel statistics
/remind — set a reminder · /reminders — list them
/myid — your Telegram ID
/cancel — cancel the current input"""


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not role_of(user.id):
        await update.message.reply_html(
            f"⛔ This is a private admin bot.\nYour ID: <code>{user.id}</code> — send it to the owner to get access.")
        return
    await update.message.reply_html(HELP)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_html(f"Your ID: <code>{update.effective_user.id}</code>")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    await update.message.reply_text("Cancelled.")


# ---- team -------------------------------------------------------------------

@require("owner")
async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or not args[0].isdigit() or (len(args) > 1 and args[1].lower() not in ("admin", "editor")):
        await update.message.reply_html(
            "Usage: <code>/addadmin user_id [admin|editor]</code>\n"
            "• <b>admin</b> — can publish, approve, manage everything except the team\n"
            "• <b>editor</b> — can only create drafts and submit them for approval\n\n"
            "The person can get their ID by sending /myid to this bot.")
        return
    user_id, role = int(args[0]), (args[1].lower() if len(args) > 1 else "admin")
    if user_id == config.OWNER_ID:
        await update.message.reply_text("That's you — the owner already has full access.")
        return
    name = None
    try:
        chat = await context.bot.get_chat(user_id)
        name = chat.full_name
    except TelegramError:
        pass
    db.set_admin(user_id, role, name)
    await update.message.reply_html(f"✅ {html.escape(name or str(user_id))} is now <b>{role}</b>.")


@require("owner")
async def cmd_removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_html("Usage: <code>/removeadmin user_id</code>")
        return
    removed = db.remove_admin(int(context.args[0]))
    await update.message.reply_text("✅ Removed." if removed else "Not found.")


@require("admin")
async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["👥 <b>Team</b>", f"• <code>{config.OWNER_ID}</code> — owner"]
    for a in db.list_admins():
        name = html.escape(a["name"] or "")
        lines.append(f"• <code>{a['user_id']}</code> {name} — {a['role']}")
    await update.message.reply_html("\n".join(lines))


# ---- channels ---------------------------------------------------------------

@require("admin")
async def cmd_addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_html(
            "Usage: <code>/addchannel @channelusername</code> or <code>/addchannel -1001234567890</code>\n"
            "The bot must already be an admin in the channel with <b>Post messages</b> permission.")
        return
    ref = context.args[0]
    ref = int(ref) if ref.lstrip("-").isdigit() else ref
    try:
        chat = await context.bot.get_chat(ref)
        if chat.type != "channel":
            await update.message.reply_text("❌ That's not a channel.")
            return
        me = await context.bot.get_chat_member(chat.id, context.bot.id)
    except TelegramError as e:
        await update.message.reply_text(f"❌ {e.message}\nIs the bot an admin of that channel?")
        return
    if me.status != ChatMemberStatus.ADMINISTRATOR or not me.can_post_messages:
        await update.message.reply_text("❌ Make the bot an admin with the 'Post messages' permission first.")
        return
    db.add_channel(chat.id, chat.title, chat.username)
    await update.message.reply_html(f"✅ Connected <b>{html.escape(chat.title)}</b> (<code>{chat.id}</code>).")


@require("admin")
async def cmd_removechannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.message.reply_html("Usage: <code>/removechannel -1001234567890</code> (see /channels)")
        return
    removed = db.remove_channel(int(context.args[0]))
    await update.message.reply_text("✅ Disconnected." if removed else "Not found.")


@require("admin")
async def cmd_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    channels = db.list_channels()
    if not channels:
        await update.message.reply_text("No channels connected. Make the bot an admin in your channel, "
                                        "or use /addchannel.")
        return
    lines = ["📢 <b>Connected channels</b>"]
    for c in channels:
        uname = f" @{c['username']}" if c["username"] else ""
        lines.append(f"• {html.escape(c['title'] or '')}{uname} — <code>{c['chat_id']}</code>")
    backup = config.BACKUP_CHANNEL
    lines.append(f"\n💾 Backup channel: <code>{backup}</code>" if backup else "\n💾 Backup: off (set BACKUP_CHANNEL_ID)")
    await update.message.reply_html("\n".join(lines))


# ---- published posts --------------------------------------------------------

@require("admin")
async def cmd_posts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    limit = int(context.args[0]) if context.args and context.args[0].isdigit() else 10
    posts = db.recent_posts(min(limit, 20))
    if not posts:
        await update.message.reply_text("No posts recorded yet.")
        return
    lines, rows = ["🗂 <b>Recent posts</b>"], []
    for p in posts:
        title = html.escape(db.channel_title(p["chat_id"]))
        lines.append(f"\n<b>#{p['id']}</b> · {title} · {fmt_ts(p['posted_at'])}"
                     f"{' · ⌛ ' + fmt_ts(p['delete_at']) if p['delete_at'] else ''}\n"
                     f"<a href=\"{post_link(p['chat_id'], p['message_id'])}\">{html.escape(p['preview'] or '')}</a>")
        rows.append([Btn(f"✏️ #{p['id']}", callback_data=f"p:edit:{p['id']}"),
                     Btn(f"🔘 #{p['id']}", callback_data=f"p:btn:{p['id']}"),
                     Btn(f"🗑 #{p['id']}", callback_data=f"p:del:{p['id']}")])
    await update.message.reply_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows),
                                    link_preview_options=LinkPreviewOptions(is_disabled=True))


@require("admin")
async def on_post_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, post_id = q.data.split(":")
    p = db.get_post(int(post_id))
    if not p or p["deleted"]:
        await q.answer("Post not found or already deleted.", show_alert=True)
        return
    await q.answer()

    if action == "del":
        await q.message.reply_html(
            f"Delete post <b>#{p['id']}</b> ({html.escape(p['preview'] or '')})?",
            reply_markup=InlineKeyboardMarkup([[Btn("🗑 Yes, delete", callback_data=f"p:delok:{p['id']}"),
                                                Btn("Keep", callback_data=f"p:keep:{p['id']}")]]))
    elif action == "delok":
        try:
            await context.bot.delete_message(p["chat_id"], p["message_id"])
        except TelegramError as e:
            await q.edit_message_text(f"❌ Could not delete: {e.message}\n"
                                      "(Telegram may block deleting messages older than 48 hours.)")
            return
        db.update_post(p["id"], deleted=1, delete_at=None)
        for job in context.job_queue.get_jobs_by_name(f"del:{p['id']}"):
            job.schedule_removal()
        await q.edit_message_text(f"🗑 Post #{p['id']} deleted.")
    elif action == "keep":
        await q.edit_message_text(f"Post #{p['id']} kept.")
    elif action == "edit":
        context.user_data["await"] = {"kind": "p_text", "id": p["id"]}
        what = "caption" if p["has_media"] else "text"
        await q.message.reply_html(f"Send the new {what} for post <b>#{p['id']}</b> "
                                   "(bold/italic/links are kept).\n\n/cancel to stop.")
    elif action == "btn":
        context.user_data["await"] = {"kind": "p_buttons", "id": p["id"]}
        await q.message.reply_html(f"{BUTTONS_HELP}\n\nSend <code>none</code> to remove all buttons.\n"
                                   "/cancel to stop.")


async def _await_post_input(update: Update, context: ContextTypes.DEFAULT_TYPE, pending):
    msg = update.effective_message
    p = db.get_post(pending["id"])
    if not p or p["deleted"]:
        context.user_data.pop("await", None)
        await msg.reply_text("That post no longer exists.")
        return
    if not msg.text:
        await msg.reply_text("Please send text, or /cancel.")
        return
    bot = context.bot

    if pending["kind"] == "p_text":
        markup = build_markup(p["buttons"])
        try:
            if p["has_media"]:
                await bot.edit_message_caption(chat_id=p["chat_id"], message_id=p["message_id"],
                                               caption=msg.text_html, parse_mode=ParseMode.HTML,
                                               reply_markup=markup)
            else:
                await bot.edit_message_text(msg.text_html, chat_id=p["chat_id"], message_id=p["message_id"],
                                            parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramError as e:
            await msg.reply_text(f"❌ Edit failed: {e.message}")
            return
        db.update_post(p["id"], preview=message_preview(msg))
    else:
        try:
            buttons = None if msg.text.strip().lower() == "none" else parse_buttons(msg.text)
        except ValueError as e:
            await msg.reply_html(f"❌ {html.escape(str(e))}\n\n{BUTTONS_HELP}")
            return
        try:
            await bot.edit_message_reply_markup(chat_id=p["chat_id"], message_id=p["message_id"],
                                                reply_markup=build_markup(buttons))
        except TelegramError as e:
            await msg.reply_text(f"❌ Edit failed: {e.message}")
            return
        db.update_post(p["id"], buttons=buttons)

    context.user_data.pop("await", None)
    await msg.reply_html(f"✅ Post <a href=\"{post_link(p['chat_id'], p['message_id'])}\">#{p['id']}</a> updated.")


AWAIT_HANDLERS = {"p_text": _await_post_input, "p_buttons": _await_post_input}
