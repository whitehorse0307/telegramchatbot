import logging

from telegram import BotCommand, Update
from telegram.ext import (Application, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler,
                          CommandHandler, ContextTypes, Defaults, MessageHandler, filters)

import channel_events
import comments
import config
import db
import manage
import posting
import promo
import reminders
import repost_admin
import stats
import userbot
from utils import has_role

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

AWAIT_HANDLERS = {**posting.AWAIT_HANDLERS, **manage.AWAIT_HANDLERS, **comments.AWAIT_HANDLERS,
                  **promo.AWAIT_HANDLERS}

COMMANDS = [
    ("start", "Help", manage.cmd_start),
    ("help", "Help", manage.cmd_start),
    ("scheduled", "Scheduled posts", posting.cmd_scheduled),
    ("posts", "Recent posts: edit / delete", manage.cmd_posts),
    ("stats", "Channel statistics", stats.cmd_stats),
    ("channels", "Connected channels", manage.cmd_channels),
    ("addchannel", "Connect a channel", manage.cmd_addchannel),
    ("removechannel", "Disconnect a channel", manage.cmd_removechannel),
    ("comments", "Comment alerts status / on / off", comments.cmd_comments),
    ("joinmode", "Join request mode", channel_events.cmd_joinmode),
    ("welcome", "Welcome message for new members", channel_events.cmd_welcome),
    ("sources", "Reposter sources", repost_admin.cmd_sources),
    ("addsource", "Add a channel/group to copy from", repost_admin.cmd_addsource),
    ("fetch", "Copy the last N posts of a channel/group", repost_admin.cmd_fetch),
    ("replace", "Reposter find & replace", repost_admin.cmd_replace),
    ("footer", "Reposter footer", repost_admin.cmd_footer),
    ("repost", "Reposter on/off", repost_admin.cmd_repost),
    ("promo", "Group posting: status / start round", promo.cmd_promo),
    ("article", "Set the article for group posting", promo.cmd_article),
    ("addgroup", "Add a group for group posting", promo.cmd_addgroup),
    ("promogroups", "Group posting list", promo.cmd_promogroups),
    ("promointerval", "Minutes between groups", promo.cmd_promointerval),
    ("remind", "Set a reminder", reminders.cmd_remind),
    ("reminders", "Your reminders", reminders.cmd_reminders),
    ("admins", "Team list", manage.cmd_admins),
    ("addadmin", "Add admin/editor (owner)", manage.cmd_addadmin),
    ("removeadmin", "Remove admin/editor (owner)", manage.cmd_removeadmin),
    ("myid", "Show your Telegram ID", manage.cmd_myid),
    ("cancel", "Cancel current input", manage.cmd_cancel),
]


async def private_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Any non-command message in private chat: either an answer to a prompt, or a new draft."""
    user, msg = update.effective_user, update.effective_message
    if not has_role(user.id, "editor"):
        await msg.reply_html(f"⛔ This is a private admin bot.\nYour ID: <code>{user.id}</code>")
        return
    pending = context.user_data.get("await")
    if pending and pending["kind"] in AWAIT_HANDLERS:
        await AWAIT_HANDLERS[pending["kind"]](update, context, pending)
        return
    context.user_data.pop("await", None)
    await posting.new_draft(update, context)


async def post_init(app: Application):
    posting.restore_jobs(app.job_queue)
    reminders.restore_jobs(app.job_queue)
    app.job_queue.run_repeating(stats.snapshot_job, interval=3600, first=10, name="snapshots")
    await app.bot.set_my_commands([BotCommand(name, desc) for name, desc, _ in COMMANDS if name != "help"])
    me = await app.bot.get_me()
    log.info("Bot @%s is running. Press Ctrl+C to stop.", me.username)
    try:
        await userbot.start(app)
    except Exception:  # noqa: BLE001 - the admin bot should keep working without the reposter
        log.exception("Reposter failed to start")
    promo.resume(app)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


def main():
    db.init()
    app = (Application.builder()
           .token(config.BOT_TOKEN)
           .defaults(Defaults(tzinfo=config.TZ))
           .post_init(post_init)
           .post_shutdown(userbot.stop)
           .build())

    private = filters.ChatType.PRIVATE
    for name, _, handler in COMMANDS:
        app.add_handler(CommandHandler(name, handler, filters=private))

    app.add_handler(CallbackQueryHandler(posting.on_draft_callback, pattern=r"^d:"))
    app.add_handler(CallbackQueryHandler(posting.on_approval_callback, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(posting.on_scheduled_callback, pattern=r"^s:"))
    app.add_handler(CallbackQueryHandler(manage.on_post_callback, pattern=r"^p:"))
    app.add_handler(CallbackQueryHandler(channel_events.on_join_callback, pattern=r"^j:"))
    app.add_handler(CallbackQueryHandler(reminders.on_reminder_callback, pattern=r"^r:"))
    app.add_handler(CallbackQueryHandler(repost_admin.on_source_callback, pattern=r"^src:"))
    app.add_handler(CallbackQueryHandler(repost_admin.on_replace_callback, pattern=r"^rep:"))
    app.add_handler(CallbackQueryHandler(repost_admin.on_fetch_callback, pattern=r"^fetch:"))
    app.add_handler(CallbackQueryHandler(comments.on_comment_callback, pattern=r"^cm:"))
    app.add_handler(CallbackQueryHandler(promo.on_promo_callback, pattern=r"^pr:"))
    app.add_handler(CallbackQueryHandler(promo.on_group_callback, pattern=r"^pg:"))

    app.add_handler(ChatJoinRequestHandler(channel_events.on_join_request))
    app.add_handler(ChatMemberHandler(channel_events.on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(channel_events.on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, channel_events.on_channel_post))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, private_router))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, comments.on_group_message))

    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
