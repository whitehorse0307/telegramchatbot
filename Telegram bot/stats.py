import html
import time
from datetime import datetime

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import db
from utils import require

DAY = 86400


async def snapshot_job(context: ContextTypes.DEFAULT_TYPE):
    """Record subscriber counts hourly so /stats can show growth."""
    for c in db.list_channels():
        try:
            db.add_snapshot(c["chat_id"], await context.bot.get_chat_member_count(c["chat_id"]))
        except TelegramError:
            pass


@require("admin")
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    channels = db.list_channels()
    if not channels:
        await update.message.reply_text("No channels connected.")
        return
    now = time.time()
    day_ago, week_ago = now - DAY, now - 7 * DAY
    today = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    blocks = []

    for c in channels:
        cid, title = c["chat_id"], html.escape(c["title"] or str(c["chat_id"]))
        try:
            members = await context.bot.get_chat_member_count(cid)
        except TelegramError as e:
            blocks.append(f"📊 <b>{title}</b>\n⚠️ {html.escape(e.message)}")
            continue

        def change(since):
            snap = db.snapshot_at_or_before(cid, since)
            return f"{members - snap['count']:+d}" if snap else "n/a"

        ev = lambda kind: db.count_events(cid, kind, week_ago)  # noqa: E731
        blocks.append(
            f"📊 <b>{title}</b>\n"
            f"👥 Subscribers: <b>{members}</b>  (24h: {change(day_ago)}, 7d: {change(week_ago)})\n"
            f"➕ Joined 7d: {ev('join')}   ➖ Left 7d: {ev('leave')}\n"
            f"🙋 Join requests 7d: {ev('request')} (approved {ev('approved')}, declined {ev('declined')})\n"
            f"📝 Posts today: {db.count_posts(cid, today)}   7d: {db.count_posts(cid, week_ago)}"
        )

    blocks.append(f"⏰ Scheduled: {len(db.drafts_by_status('scheduled'))}   "
                  f"📨 Awaiting approval: {len(db.drafts_by_status('pending'))}")
    await update.message.reply_html("\n\n".join(blocks))
