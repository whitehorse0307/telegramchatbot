import asyncio
import os
import random
from collections import defaultdict, deque

from telegram import Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from llm import (
    GROUP_RANDOM_REPLY_CHANCE,
    HANDOFF_TOKEN,
    HISTORY_LIMIT,
    MODELS,
    PERSONA_NAME,
    generate_reply,
    log,
    typing_delay,
)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))


def should_reply(update: Update, bot_username: str, bot_id: int) -> bool:
    msg = update.effective_message
    if update.effective_chat.type == ChatType.PRIVATE:
        return True
    text = (msg.text or "").lower()
    if f"@{bot_username.lower()}" in text or PERSONA_NAME.lower() in text:
        return True
    if msg.reply_to_message and msg.reply_to_message.from_user.id == bot_id:
        return True
    return random.random() < GROUP_RANDOM_REPLY_CHANCE


async def keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int, seconds: float):
    end = asyncio.get_running_loop().time() + seconds
    while True:
        await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
        remaining = end - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(4.5, remaining))


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not msg.text:
        return

    is_group = chat.type != ChatType.PRIVATE
    sender = msg.from_user.first_name if msg.from_user else "someone"
    content = f"[{sender}]: {msg.text}" if is_group else msg.text
    histories[chat.id].append({"role": "user", "content": content})

    if not should_reply(update, context.bot.username, context.bot.id):
        return

    # Humans don't answer instantly
    await asyncio.sleep(random.uniform(1.0, 4.0))

    try:
        parts = await generate_reply(list(histories[chat.id]))
    except Exception:
        log.exception("LLM request failed")
        return
    if parts == [HANDOFF_TOKEN]:
        parts = ["yeah i'm a bot lol"]

    histories[chat.id].append({"role": "assistant", "content": "\n||\n".join(parts)})

    for i, part in enumerate(parts):
        await keep_typing(context, chat.id, typing_delay(part))
        if i == 0 and is_group:
            await msg.reply_text(part)
        else:
            await context.bot.send_message(chat.id, part)


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("hey 👋 what's up")


async def on_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    histories.pop(update.effective_chat.id, None)
    await update.effective_message.reply_text("ok, fresh start")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("reset", on_reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    log.info("Running as %s, model order: %s", PERSONA_NAME, ", ".join(map(str, MODELS)))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
