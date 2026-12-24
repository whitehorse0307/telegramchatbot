import asyncio
import os
import random
import sys
import time

from telethon import TelegramClient, events
from telethon.tl.types import User

from llm import AI_BOT_NAME, HISTORY_LIMIT, MODELS, PERSONA_NAME, generate_reply, log, typing_delay


def csv(name: str) -> set[str]:
    return {v.strip().lstrip("@").lower() for v in os.getenv(name, "").split(",") if v.strip()}


API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
API_HASH = os.getenv("TELEGRAM_API_HASH", "")
SESSION = os.getenv("USERBOT_SESSION", "userbot")
ALLOWED_CHATS = csv("USERBOT_ALLOWED_CHATS")
IGNORED_CHATS = csv("USERBOT_IGNORED_CHATS")
REPLY_IN_GROUPS = os.getenv("USERBOT_REPLY_IN_GROUPS", "false").lower() == "true"
PAUSE_AFTER_MANUAL = int(os.getenv("USERBOT_PAUSE_MINUTES_AFTER_MANUAL", "30")) * 60
REPLY_DELAY_MIN = float(os.getenv("USERBOT_REPLY_DELAY_MIN", "1"))
REPLY_DELAY_MAX = float(os.getenv("USERBOT_REPLY_DELAY_MAX", "3"))

client = TelegramClient(SESSION, API_ID, API_HASH)

enabled = True
pending: dict[int, asyncio.Task] = {}
paused_until: dict[int, float] = {}
sending: set[int] = set()


def chat_keys(chat) -> set[str]:
    keys = {str(chat.id)}
    if getattr(chat, "username", None):
        keys.add(chat.username.lower())
    return keys


def chat_allowed(chat) -> bool:
    keys = chat_keys(chat)
    if keys & IGNORED_CHATS:
        return False
    return not ALLOWED_CHATS or bool(keys & ALLOWED_CHATS)


def describe(msg) -> str:
    if msg.message:
        return msg.message
    if msg.photo:
        return "[sent a photo]"
    if msg.sticker:
        return "[sent a sticker]"
    if msg.voice:
        return "[sent a voice message]"
    if msg.video or msg.gif:
        return "[sent a video]"
    if msg.media:
        return "[sent a file]"
    return ""


async def build_history(chat_id: int, is_group: bool) -> list[dict]:
    msgs = await client.get_messages(chat_id, limit=HISTORY_LIMIT)
    history: list[dict] = []
    for m in reversed(msgs):
        text = describe(m)
        if not text:
            continue
        if m.out:
            role = "assistant"
        else:
            role = "user"
            if is_group:
                sender = await m.get_sender()
                name = getattr(sender, "first_name", None) or getattr(sender, "title", None) or "someone"
                text = f"[{name}]: {text}"
        if history and history[-1]["role"] == role:
            history[-1]["content"] += "\n" + text
        else:
            history.append({"role": role, "content": text})
    while history and history[0]["role"] == "assistant":
        history.pop(0)
    return history


async def respond(event) -> None:
    chat_id = event.chat_id
    # Wait a bit so several quick messages get one combined answer
    await asyncio.sleep(random.uniform(REPLY_DELAY_MIN, REPLY_DELAY_MAX))
    if not enabled or paused_until.get(chat_id, 0) > time.time():
        return

    await client.send_read_acknowledge(chat_id)
    history = await build_history(chat_id, not event.is_private)
    if not history or history[-1]["role"] != "user":
        return

    started = time.time()
    try:
        async with client.action(chat_id, "typing"):
            parts = await generate_reply(history)
    except Exception:
        log.exception("LLM request failed")
        return
    generation_time = time.time() - started

    sending.add(chat_id)
    try:
        for i, part in enumerate(parts):
            delay = typing_delay(part)
            if i == 0:
                delay = max(0.0, delay - generation_time)
            async with client.action(chat_id, "typing"):
                await asyncio.sleep(delay)
            if paused_until.get(chat_id, 0) > time.time():
                return
            reply_to = event.id if i == 0 and not event.is_private else None
            await client.send_message(chat_id, part, reply_to=reply_to)
    finally:
        sending.discard(chat_id)
    log.info("Replied in chat %s (model took %.1fs)", chat_id, generation_time)


@client.on(events.NewMessage(incoming=True))
async def on_incoming(event):
    if not enabled or event.is_channel and not event.is_group:
        return
    sender = await event.get_sender()
    if not isinstance(sender, User) or sender.bot or sender.id == 777000:
        return

    chat = await event.get_chat()
    if not chat_allowed(chat):
        return
    if event.is_group:
        if not REPLY_IN_GROUPS:
            return
        replied_to_me = False
        if event.is_reply:
            replied = await event.get_reply_message()
            replied_to_me = bool(replied and replied.out)
        if not (event.mentioned or replied_to_me):
            return
    if paused_until.get(event.chat_id, 0) > time.time():
        minutes = (paused_until[event.chat_id] - time.time()) / 60
        log.info("Skipped message in chat %s: paused for %.0f more min because you typed there", event.chat_id, minutes)
        return

    old = pending.get(event.chat_id)
    if old and not old.done():
        old.cancel()
    pending[event.chat_id] = asyncio.create_task(respond(event))


@client.on(events.NewMessage(outgoing=True))
async def on_outgoing(event):
    global enabled
    me = await client.get_me()
    text = (event.raw_text or "").strip().lower()

    if event.chat_id == me.id and text.startswith("/ai"):
        if text == "/ai on":
            enabled = True
            paused_until.clear()
        elif text == "/ai off":
            enabled = False
            for task in pending.values():
                task.cancel()
        state = "ON" if enabled else "OFF"
        await event.reply(
            f"AI auto-reply is {state}.\n/ai on - turn on\n/ai off - turn off\n"
            f"Paused chats: {sum(1 for t in paused_until.values() if t > time.time())}"
        )
        return

    if event.chat_id in sending or event.chat_id == me.id:
        return
    if not PAUSE_AFTER_MANUAL:
        return
    # You typed yourself in this chat: step aside for a while
    paused_until[event.chat_id] = time.time() + PAUSE_AFTER_MANUAL
    task = pending.get(event.chat_id)
    if task and not task.done():
        task.cancel()


def main():
    if not API_ID or not API_HASH:
        raise SystemExit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env (from https://my.telegram.org)")
    if sys.stdin is not None and sys.stdin.isatty():
        client.start()
    else:
        client.loop.run_until_complete(client.connect())
        if not client.loop.run_until_complete(client.is_user_authorized()):
            raise SystemExit("This account isn't logged in. Log in from the dashboard first.")
    me = client.loop.run_until_complete(client.get_me())
    log.info(
        "Logged in as @%s, persona %s, AI bot %s, model order: %s",
        me.username,
        PERSONA_NAME,
        AI_BOT_NAME,
        ", ".join(map(str, MODELS)),
    )
    log.info("Send '/ai off' or '/ai on' to your Saved Messages to control it")
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
