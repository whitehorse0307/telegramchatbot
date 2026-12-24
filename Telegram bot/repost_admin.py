"""Bot commands for managing the reposter: sources, find & replace, footer, on/off."""
import html

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import db
import userbot
from utils import require

NOT_RUNNING = ("⚠️ The reposter isn't running.\n"
               "1. Put API_ID and API_HASH in .env (from my.telegram.org)\n"
               "2. Run <code>python login.py</code> once\n"
               "3. Restart the bot")


def _command_arg(update: Update, use_html=False):
    text = update.message.text_html if use_html else update.message.text
    parts = text.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


@require("admin")
async def cmd_addsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ref = _command_arg(update)
    if not ref:
        await update.message.reply_html(
            "Usage:\n<code>/addsource @channelname</code>\n<code>/addsource https://t.me/channelname</code>\n"
            "<code>/addsource -1001234567890</code>\n<code>/addsource part of the name</code> (searches chats you've joined)\n\n"
            "Your account must have joined the channel/group.")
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
        chat_id, title, username = found[0]
        db.add_source(chat_id, title, username)
        await update.message.reply_html(f"✅ Source added: <b>{html.escape(title)}</b>\n"
                                        "New posts there will be copied to your channels.")
        return
    context.user_data["source_candidates"] = {str(c[0]): c for c in found}
    rows = [[Btn(title[:60], callback_data=f"src:add:{chat_id}")] for chat_id, title, _ in found]
    await update.message.reply_text("Which one?", reply_markup=InlineKeyboardMarkup(rows))


FETCH_MAX = 100


@require("admin")
async def cmd_fetch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = _command_arg(update)
    parts = arg.rsplit(None, 1)
    count = 20
    if len(parts) == 2 and parts[1].isdigit():
        arg, count = parts[0], min(int(parts[1]), FETCH_MAX)
    if not arg:
        await update.message.reply_html(
            "Copy the latest posts of a channel/group to your channels (oldest first):\n"
            "<code>/fetch @channelname</code> — last 20 posts\n"
            "<code>/fetch @channelname 50</code> — last 50 (max 100)\n"
            "<code>/fetch part of the name 20</code> — for private channels/groups you've joined\n\n"
            "Your /replace rules and /footer are applied.")
        return
    if not userbot.is_running():
        await update.message.reply_html(NOT_RUNNING)
        return
    arg = arg.removeprefix("https://").removeprefix("http://").removeprefix("t.me/")
    found = [f for f in await userbot.resolve(arg) if f[0] not in db.channel_ids()]
    if not found:
        await update.message.reply_text("❌ Not found. Make sure your account has joined it, then try again.")
        return
    if len(found) == 1:
        await _start_fetch(update.message, context, found[0], count)
        return
    context.user_data["fetch_candidates"] = {str(c[0]): c for c in found}
    rows = [[Btn(title[:60], callback_data=f"fetch:{chat_id}:{count}")] for chat_id, title, _ in found]
    await update.message.reply_text("Which one?", reply_markup=InlineKeyboardMarkup(rows))


@require("admin")
async def on_fetch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, chat_id, count = q.data.split(":")
    cand = context.user_data.get("fetch_candidates", {}).get(chat_id)
    if not cand:
        await q.answer("Expired — run /fetch again.", show_alert=True)
        return
    await q.answer()
    await q.edit_message_text(f"Selected: {cand[1]}")
    await _start_fetch(q.message, context, cand, int(count))


async def _start_fetch(message, context, cand, count):
    chat_id, title, _ = cand
    if context.bot_data.get("fetch_running"):
        await message.reply_text("⏳ Another fetch is still running. Wait for it to finish.")
        return
    await message.reply_html(f"⏳ Copying the last <b>{count}</b> posts from <b>{html.escape(title)}</b>… "
                             "I'll tell you when it's done.")

    async def run():
        context.bot_data["fetch_running"] = True
        try:
            copied = await userbot.fetch_recent(chat_id, title, count)
            await message.reply_html(f"✅ Done: {copied} posts copied from <b>{html.escape(title)}</b>.")
        except Exception as e:  # noqa: BLE001 - report to the admin instead of failing silently
            await message.reply_text(f"❌ Fetch failed: {e}")
        finally:
            context.bot_data["fetch_running"] = False

    context.application.create_task(run())


def _sources_view():
    sources = db.list_sources()
    if not sources:
        return "No sources yet. Add one with /addsource", None
    on = db.get_setting("repost_enabled", "on") == "on"
    lines = [f"🔁 <b>Reposter sources</b> — {'▶️ running' if on else '⏸ paused (/repost on)'}"]
    rows = []
    for s in sources:
        state = "▶️" if s["enabled"] else "⏸"
        uname = f" @{s['username']}" if s["username"] else ""
        lines.append(f"{state} {html.escape(s['title'] or '')}{uname} — {s['reposted']} reposted")
        rows.append([Btn(("⏸ Pause " if s["enabled"] else "▶️ Resume ") + (s["title"] or "")[:25],
                         callback_data=f"src:tog:{s['chat_id']}"),
                     Btn("✖ Remove", callback_data=f"src:del:{s['chat_id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@require("admin")
async def cmd_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = _sources_view()
    await update.message.reply_html(text, reply_markup=markup)


@require("admin")
async def on_source_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, chat_id = q.data.split(":")
    if action == "add":
        cand = context.user_data.get("source_candidates", {}).get(chat_id)
        if not cand:
            await q.answer("Expired — run /addsource again.", show_alert=True)
            return
        db.add_source(*cand)
        await q.answer("Added.")
        await q.edit_message_text(f"✅ Source added: {cand[1]}")
        return
    src = db.get_source(int(chat_id))
    if not src:
        await q.answer("Already removed.")
        return
    if action == "tog":
        db.set_source_enabled(src["chat_id"], not src["enabled"])
    elif action == "del":
        db.remove_source(src["chat_id"])
    await q.answer("Done.")
    text, markup = _sources_view()
    await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


@require("admin")
async def cmd_replace(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = _command_arg(update)
    if "=>" in arg:
        find, repl = (s.strip() for s in arg.split("=>", 1))
        if not find:
            await update.message.reply_text("❌ The text to find can't be empty.")
            return
        db.add_replacement(find, repl)
        shown = f"“{html.escape(repl)}”" if repl else "<i>(removed)</i>"
        await update.message.reply_html(f"✅ “{html.escape(find)}” → {shown}")
        return
    reps = db.list_replacements()
    lines = ["🔤 <b>Find &amp; replace</b> (case-insensitive, applied to every repost)",
             "Add: <code>/replace old text =&gt; new text</code>",
             "Remove a word: <code>/replace word =&gt;</code>", ""]
    lines += [f"#{r['id']}: “{html.escape(r['find'])}” → “{html.escape(r['repl'])}”" for r in reps] or ["No rules yet."]
    rows = [[Btn(f"✖ Delete #{r['id']}", callback_data=f"rep:del:{r['id']}")] for r in reps]
    await update.message.reply_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows) if rows else None)


@require("admin")
async def on_replace_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rep_id = int(q.data.split(":")[2])
    db.remove_replacement(rep_id)
    await q.answer(f"Rule #{rep_id} deleted.")
    await q.message.reply_text(f"✖ Rule #{rep_id} deleted.")


@require("admin")
async def cmd_footer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = _command_arg(update, use_html=True)
    if not arg:
        current = db.get_setting("repost_footer")
        await update.message.reply_html(
            f"Footer added to every repost:\n{current or '<i>none</i>'}\n\n"
            "<code>/footer Your text</code> — set it (bold, italic and links are kept)\n"
            "<code>/footer off</code> — remove it")
        return
    off = arg.lower() == "off"
    db.set_setting("repost_footer", None if off else arg)
    await update.message.reply_html("✅ Footer removed." if off else f"✅ Footer set:\n{arg}")


@require("admin")
async def cmd_repost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = _command_arg(update).lower()
    if arg in ("on", "off"):
        db.set_setting("repost_enabled", arg)
        await update.message.reply_text("▶️ Reposting resumed." if arg == "on" else "⏸ Reposting paused.")
        return
    state = db.get_setting("repost_enabled", "on")
    running = "connected" if userbot.is_running() else "not connected"
    await update.message.reply_html(f"Reposter: <b>{state}</b> (account {running})\n"
                                    "<code>/repost on</code> or <code>/repost off</code>")
