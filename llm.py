import asyncio
import logging
import os
import random
import re

from dotenv import load_dotenv
from openai import AsyncOpenAI

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODELS = os.getenv("GEMINI_MODELS", "gemini-3.1-flash-lite,gemini-flash-lite-latest")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODELS = os.getenv("OPENROUTER_MODELS", "z-ai/glm-5.3:free,google/gemma-4-31b-it:free")
PROVIDER_COOLDOWN_SECONDS = int(os.getenv("PROVIDER_COOLDOWN_SECONDS", "120"))
PERSONA_NAME = os.getenv("PERSONA_NAME", "Alex")
PERSONA_DESCRIPTION = os.getenv("PERSONA_DESCRIPTION", "friendly, laid-back, a bit sarcastic")
GROUP_RANDOM_REPLY_CHANCE = float(os.getenv("GROUP_RANDOM_REPLY_CHANCE", "0.15"))
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "30"))

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("chatbot")

HANDOFF_TOKEN = "[HANDOFF]"

AI_QUESTION = re.compile(
    r"\b(are|r)\s+(you|u|ya)\s+(a\s+|an\s+)?(bot|ai|a\.i\.|robot|chat\s*bot|gpt|real|human|automated)\b"
    r"|\bis\s+(this|that|it)\s+(a\s+|an\s+)?(bot|ai|robot|chat\s*bot|gpt|automated)\b"
    r"|\b(chat\s*gpt|chatbot|auto[- ]?reply)\b"
    r"|\b(you|u)('re|\s+are)\s+(a\s+|an\s+)?(bot|ai|robot)\b"
    r"|(ти|ты)\s+(бот|ші|ии|робот|людина|человек|нейромережа|нейросеть)"
    r"|(це|это)\s+(бот|ші|ии|нейромережа|нейросеть)"
    r"|штучн\w*\s+інтелект|искусственн\w*\s+интеллект|нейромереж|нейросет|чат\s*бот|автовідповід|автоответ",
    re.IGNORECASE,
)


def is_ai_question(text: str) -> bool:
    return bool(AI_QUESTION.search(text or ""))


SYSTEM_PROMPT = f"""You are {PERSONA_NAME}, chatting on Telegram. Persona: {PERSONA_DESCRIPTION}

How you write:
- Like a real person texting: short, casual, mostly lowercase, contractions, slang where it fits.
- Usually 1-2 short sentences. Never write essays, lists, headings or markdown.
- Don't be overly helpful or polite. No "Great question!", no "I'd be happy to help", no "As an AI".
- Have opinions, moods, and preferences. Joke around, tease a little, use emojis sparingly.
- Occasional small typos or "lol", "tbh", "ngl" are fine, but don't overdo it.
- Reply in the same language the other person writes in.
- If you want to send multiple separate texts, separate them with a line containing only "||".
- In group chats, messages are prefixed with the sender's name like "[Name]: text". Don't prefix your own replies.

Handoff rule: only if the LATEST incoming message itself asks or hints whether you are a bot, an AI, automated, or a real person, reply with exactly {HANDOFF_TOKEN} and nothing else - the real person will answer that themselves. Earlier messages about this topic don't count; if the latest message is about something else, just reply normally and don't bring the topic up."""


class Model:
    def __init__(self, provider: str, client: AsyncOpenAI, name: str):
        self.provider = provider
        self.client = client
        self.name = name
        self.blocked_until = 0.0

    def __str__(self):
        return f"{self.provider}/{self.name}"


def build_models() -> list[Model]:
    models: list[Model] = []
    if GEMINI_API_KEY:
        gemini = AsyncOpenAI(
            api_key=GEMINI_API_KEY,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            timeout=30,
            max_retries=0,
        )
        models += [Model("gemini", gemini, m.strip()) for m in GEMINI_MODELS.split(",") if m.strip()]
    if OPENROUTER_API_KEY:
        openrouter = AsyncOpenAI(
            api_key=OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            timeout=45,
            max_retries=0,
        )
        models += [
            Model("openrouter", openrouter, m.strip()) for m in OPENROUTER_MODELS.split(",") if m.strip()
        ]
    if not models:
        raise SystemExit("Set GEMINI_API_KEY and/or OPENROUTER_API_KEY in .env")
    return models


MODELS = build_models()


TYPING_CHARS_PER_SEC = float(os.getenv("TYPING_CHARS_PER_SEC", "15"))
TYPING_MAX_SECONDS = float(os.getenv("TYPING_MAX_SECONDS", "4"))


def typing_delay(text: str) -> float:
    speed = TYPING_CHARS_PER_SEC * random.uniform(0.8, 1.2)
    return min(0.3 + len(text) / speed, TYPING_MAX_SECONDS)


def clean(text: str) -> list[str]:
    text = re.sub(r"\*\*|__|`", "", text).strip()
    parts = [p.strip() for p in re.split(r"\n?\s*\|\|\s*\n?", text)]
    return [p for p in parts if p][:4]


async def generate_reply(history: list[dict]) -> list[str]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history]
    now = asyncio.get_running_loop().time()
    available = [m for m in MODELS if m.blocked_until <= now]
    # If everything is cooling down, still try them all rather than going silent
    for model in available or MODELS:
        try:
            resp = await model.client.chat.completions.create(
                model=model.name, messages=messages, temperature=0.9, max_tokens=1000
            )
            content = resp.choices[0].message.content or ""
            if HANDOFF_TOKEN in content:
                return [HANDOFF_TOKEN]
            parts = clean(content)
            if parts:
                return parts
            log.warning("%s returned an empty reply, trying next", model)
        except Exception as e:
            log.warning("%s failed (%s: %s), trying next", model, type(e).__name__, str(e)[:200])
            model.blocked_until = asyncio.get_running_loop().time() + PROVIDER_COOLDOWN_SECONDS
    raise RuntimeError("All LLM providers failed")
