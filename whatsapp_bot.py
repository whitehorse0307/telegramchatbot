import asyncio
import logging
import os
import random
import sys
import time
from collections import defaultdict, deque

from neonize.aioze.client import NewAClient
from neonize.aioze.events import ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv
from neonize.utils import Jid2String
from neonize.utils.enum import ChatPresence, ChatPresenceMedia, ReceiptType

from llm import AI_BOT_NAME, HISTORY_LIMIT, MODELS, PERSONA_NAME, generate_reply, log, typing_delay

for name in ("neonize", "whatsmeow", "Whatsmeow"):
    logging.getLogger(name).setLevel(logging.WARNING)
# Only text is sent, so the missing-ffmpeg warning is noise
logging.getLogger("neonize.utils.ffmpeg").setLevel(logging.ERROR)


def csv(name: str) -> set[str]:
    values = (v.strip().lower() for v in os.getenv(name, "").split(","))
    return {v.lstrip("+@").split("@")[0].replace(" ", "") for v in values if v}


SESSION = os.getenv("WHATSAPP_SESSION", "whatsapp")
PAIR_PHONE = "".join(c for c in os.getenv("WHATSAPP_PAIR_PHONE", "") if c.isdigit())
ALLOWED_CHATS = csv("USERBOT_ALLOWED_CHATS")
IGNORED_CHATS = csv("USERBOT_IGNORED_CHATS")
REPLY_IN_GROUPS = os.getenv("USERBOT_REPLY_IN_GROUPS", "false").lower() == "true"
PAUSE_AFTER_MANUAL = float(os.getenv("USERBOT_PAUSE_MINUTES_AFTER_MANUAL", "30")) * 60
REPLY_DELAY_MIN = float(os.getenv("USERBOT_REPLY_DELAY_MIN", "1"))
REPLY_DELAY_MAX = float(os.getenv("USERBOT_REPLY_DELAY_MAX", "3"))

client = NewAClient(f"{SESSION}.sqlite3")

enabled = True
pair_requested = False
my_ids: set[str] = set()
# WhatsApp linked devices can't fetch old messages, so history is kept from when this process started
histories: dict[str, deque] = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))
pending: dict[str, asyncio.Task] = {}
paused_until: dict[str, float] = {}
sent_ids: set[str] = set()


def message_text(msg) -> str:
    m = msg.Message
    text = m.conversation or m.extendedTextMessage.text
    if text:
        return text
    for field, label in (
        ("imageMessage", "a photo"),
        ("videoMessage", "a video"),
        ("documentMessage", "a file"),
    ):
        if m.HasField(field):
            caption = getattr(m, field).caption
            return f"[sent {label}] {caption}".strip()
    if m.HasField("stickerMessage"):
        return "[sent a sticker]"
    if m.HasField("audioMessage"):
        return "[sent a voice message]"
    if m.HasField("locationMessage"):
        return "[sent a location]"
    if m.HasField("contactMessage"):
        return "[sent a contact]"
    return ""


def context_info(msg):
    m = msg.Message
    for field in ("extendedTextMessage", "imageMessage", "videoMessage", "documentMessage", "audioMessage", "stickerMessage"):
        if m.HasField(field):
            return getattr(m, field).contextInfo
    return None


def chat_keys(msg) -> set[str]:
    src = msg.Info.MessageSource
    keys = {src.Chat.User, src.Sender.User, src.SenderAlt.User, msg.Info.Pushname.lower()}
    return {k for k in keys if k}


def chat_allowed(msg) -> bool:
    keys = chat_keys(msg)
    if keys & IGNORED_CHATS:
        return False
    return not ALLOWED_CHATS or bool(keys & ALLOWED_CHATS)


def add_history(chat: str, role: str, text: str) -> None:
    history = histories[chat]
    if history and history[-1]["role"] == role:
        history[-1]["content"] += "\n" + text
    else:
        history.append({"role": role, "content": text})


def history_for(chat: str) -> list[dict]:
    history = [dict(h) for h in histories[chat]]
    while history and history[0]["role"] == "assistant":
        history.pop(0)
    return history


async def set_typing(chat_jid, typing: bool) -> None:
    state = ChatPresence.CHAT_PRESENCE_COMPOSING if typing else ChatPresence.CHAT_PRESENCE_PAUSED
    try:
        await client.send_chat_presence(chat_jid, state, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)
    except Exception:
        pass


async def respond(msg) -> None:
    src = msg.Info.MessageSource
    chat = Jid2String(src.Chat)
    # Wait a bit so several quick messages get one combined answer
    await asyncio.sleep(random.uniform(REPLY_DELAY_MIN, REPLY_DELAY_MAX))
    if not enabled or paused_until.get(chat, 0) > time.time():
        return

    try:
        await client.mark_read(msg.Info.ID, chat=src.Chat, sender=src.Sender, receipt=ReceiptType.READ)
    except Exception:
        pass
    history = history_for(chat)
    if not history or history[-1]["role"] != "user":
        return

    started = time.time()
    await set_typing(src.Chat, True)
    try:
        parts = await generate_reply(history)
    except Exception:
        log.exception("LLM request failed")
        await set_typing(src.Chat, False)
        return
    generation_time = time.time() - started

    for i, part in enumerate(parts):
        delay = typing_delay(part)
        if i == 0:
            delay = max(0.0, delay - generation_time)
        await set_typing(src.Chat, True)
        await asyncio.sleep(delay)
        if paused_until.get(chat, 0) > time.time():
            await set_typing(src.Chat, False)
            return
        resp = await client.send_message(src.Chat, part)
        sent_ids.add(resp.ID)
        add_history(chat, "assistant", part)
    await set_typing(src.Chat, False)
    log.info("Replied in chat %s (model took %.1fs)", src.Chat.User, generation_time)


async def handle_own_message(msg, chat: str, text: str) -> None:
    global enabled
    src = msg.Info.MessageSource
    if msg.Info.ID in sent_ids:
        sent_ids.discard(msg.Info.ID)
        return
    if src.Chat.User in my_ids:
        command = text.strip().lower()
        if command in ("/ai on", "/ai off", "/ai"):
            if command == "/ai on":
                enabled = True
                paused_until.clear()
            elif command == "/ai off":
                enabled = False
                for task in pending.values():
                    task.cancel()
            state = "ON" if enabled else "OFF"
            paused = sum(1 for t in paused_until.values() if t > time.time())
            resp = await client.send_message(
                src.Chat, f"AI auto-reply is {state}.\n/ai on - turn on\n/ai off - turn off\nPaused chats: {paused}"
            )
            sent_ids.add(resp.ID)
        return
    if text:
        add_history(chat, "assistant", text)
    if PAUSE_AFTER_MANUAL:
        # You typed yourself in this chat: step aside for a while
        paused_until[chat] = time.time() + PAUSE_AFTER_MANUAL
        task = pending.get(chat)
        if task and not task.done():
            task.cancel()


@client.event(MessageEv)
async def on_message(_: NewAClient, msg) -> None:
    src = msg.Info.MessageSource
    if src.Chat.Server in ("broadcast", "newsletter") or src.Chat.User == "status":
        return
    chat = Jid2String(src.Chat)
    text = message_text(msg)

    if src.IsFromMe:
        await handle_own_message(msg, chat, text)
        return
    if not enabled or not text or not chat_allowed(msg):
        return

    if src.IsGroup:
        if not REPLY_IN_GROUPS:
            return
        ctx = context_info(msg)
        mentioned = bool(ctx) and any(j.split("@")[0] in my_ids for j in ctx.mentionedJID)
        replied_to_me = bool(ctx) and ctx.participant.split("@")[0] in my_ids
        add_history(chat, "user", f"[{msg.Info.Pushname or 'someone'}]: {text}")
        if not (mentioned or replied_to_me):
            return
    else:
        add_history(chat, "user", text)

    if paused_until.get(chat, 0) > time.time():
        minutes = (paused_until[chat] - time.time()) / 60
        log.info("Skipped message in chat %s: paused for %.0f more min because you typed there", src.Chat.User, minutes)
        return

    old = pending.get(chat)
    if old and not old.done():
        old.cancel()
    pending[chat] = asyncio.create_task(respond(msg))


@client.qr
async def on_qr(_: NewAClient, data: bytes) -> None:
    global pair_requested
    # The dashboard reads these lines and shows the QR code or the 8-character code
    print(f"WA_QR {data.decode()}", flush=True)
    # WhatsApp only accepts a pairing-code request after the first QR has been issued
    if PAIR_PHONE and not pair_requested:
        pair_requested = True
        try:
            code = await client.PairPhone(PAIR_PHONE, show_push_notification=True)
            print(f"WA_PAIRCODE {code}", flush=True)
        except Exception as e:
            print(f"WA_PAIR_ERROR {e}", flush=True)


@client.event(PairStatusEv)
async def on_pair(_: NewAClient, ev) -> None:
    log.info("Device linked, finishing login…")


@client.event(ConnectedEv)
async def on_connected(_: NewAClient, __) -> None:
    me = await client.get_me()
    my_ids.update(filter(None, [me.JID.User, me.LID.User]))
    print(f"WhatsApp connected as +{me.JID.User} ({me.PushName})", flush=True)
    log.info("Persona %s, AI bot %s, model order: %s", PERSONA_NAME, AI_BOT_NAME, ", ".join(map(str, MODELS)))
    log.info("Send '/ai off' or '/ai on' to yourself (Message yourself chat) to control it")


@client.event(LoggedOutEv)
async def on_logged_out(_: NewAClient, __) -> None:
    print("WA_LOGGED_OUT", flush=True)
    log.warning("WhatsApp logged this device out. Link it again from the dashboard.")
    os._exit(3)


async def main() -> None:
    await client.connect()
    await client.idle()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
