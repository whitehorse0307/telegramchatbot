import html
import logging
import re
import time
from datetime import datetime, time as dtime

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import db
from utils import WHEN_HELP, fmt_ts, parse_when, require

log = logging.getLogger(__name__)

USAGE = (
    "Usage:\n"
    "<code>/remind 18:00 Post the evening news</code>\n"
    "<code>/remind +2h Check comments</code>\n"
    "<code>/remind 2026-12-24 09:00 Christmas post</code>\n"
    "<code>/remind daily 09:00 Morning post</code>\n\n" + WHEN_HELP
)


def schedule_reminder(job_queue, r):
    name = f"rem:{r['id']}"
    if r["daily_time"]:
        hour, minute = map(int, r["daily_time"].split(":"))
        job_queue.run_daily(_reminder_job, time=dtime(hour, minute, tzinfo=config.TZ), data=r["id"], name=name)
    else:
        when = max(r["run_at"], time.time() + 2)
        job_queue.run_once(_reminder_job, when=datetime.fromtimestamp(when, config.TZ), data=r["id"], name=name)


async def _reminder_job(context: ContextTypes.DEFAULT_TYPE):
    r = db.get_reminder(context.job.data)
    if not r or not r["active"]:
        return
    try:
        await context.bot.send_message(r["user_id"], f"⏰ Reminder: {r['text']}")
    except TelegramError as e:
        log.warning("Reminder %s failed: %s", r["id"], e)
    if not r["daily_time"]:
        db.deactivate_reminder(r["id"])


def restore_jobs(job_queue):
    for r in db.active_reminders():
        schedule_reminder(job_queue, r)


@require("editor")
async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = update.message.text.split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    run_at = daily = None

    m = re.fullmatch(r"daily\s+(\d{1,2}):(\d{2})\s+(.+)", rest, re.S | re.I)
    if m:
        hour, minute, text = int(m[1]), int(m[2]), m[3].strip()
        if hour > 23 or minute > 59:
            await update.message.reply_html("❌ Invalid time.\n\n" + USAGE)
            return
        daily = f"{hour:02d}:{minute:02d}"
    else:
        m = (re.fullmatch(r"(\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}|\d{1,2}\.\d{1,2}\.\d{4}\s+\d{1,2}:\d{2})\s+(.+)",
                          rest, re.S)
             or re.fullmatch(r"(\S+)\s+(.+)", rest, re.S))
        when = parse_when(m[1]) if m else None
        if not when:
            await update.message.reply_html(USAGE)
            return
        if when.timestamp() <= time.time():
            await update.message.reply_text("❌ That time is in the past.")
            return
        run_at, text = when.timestamp(), m[2].strip()

    rid = db.add_reminder(update.effective_user.id, text, run_at, daily)
    schedule_reminder(context.job_queue, db.get_reminder(rid))
    when_text = f"every day at {daily}" if daily else f"at {fmt_ts(run_at)}"
    await update.message.reply_html(f"✅ Reminder #{rid} set {when_text}:\n{html.escape(text)}")


@require("editor")
async def cmd_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items = db.list_reminders(update.effective_user.id)
    if not items:
        await update.message.reply_html("No active reminders.\n\n" + USAGE)
        return
    lines, rows = ["⏰ <b>Your reminders</b>"], []
    for r in items:
        when = f"daily {r['daily_time']}" if r["daily_time"] else fmt_ts(r["run_at"])
        lines.append(f"#{r['id']} · {when} · {html.escape(r['text'])}")
        rows.append([Btn(f"✖ Delete #{r['id']}", callback_data=f"r:x:{r['id']}")])
    await update.message.reply_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


@require("editor")
async def on_reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rid = int(q.data.split(":")[2])
    r = db.get_reminder(rid)
    if not r or r["user_id"] != q.from_user.id or not r["active"]:
        await q.answer("Reminder not found.", show_alert=True)
        return
    db.deactivate_reminder(rid)
    for job in context.job_queue.get_jobs_by_name(f"rem:{rid}"):
        job.schedule_removal()
    await q.answer(f"Reminder #{rid} deleted.")
    await q.message.reply_text(f"✖ Reminder #{rid} deleted.")
