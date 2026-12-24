import asyncio
import logging
import os
import random
import re

from dotenv import load_dotenv
from openai import AsyncOpenAI

from ai_bots import PROVIDERS, get_ai_bot, model_names
from prompts import build_system_prompt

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


class Model:
    def __init__(self, provider: str, client: AsyncOpenAI, name: str):
        self.provider = provider
        self.client = client
        self.name = name
        self.blocked_until = 0.0

    def __str__(self):
        return f"{self.provider}/{self.name}"


def provider_models(provider: str, api_key: str, names: list[str], base_url: str = "", label: str = "") -> list[Model]:
    _, default_url, timeout = PROVIDERS[provider]
    client = AsyncOpenAI(api_key=api_key, base_url=base_url or default_url, timeout=timeout, max_retries=0)
    return [Model(label or provider, client, name) for name in names]


def default_models() -> list[Model]:
    models: list[Model] = []
    if GEMINI_API_KEY:
        models += provider_models("gemini", GEMINI_API_KEY, [m.strip() for m in GEMINI_MODELS.split(",") if m.strip()])
    if OPENROUTER_API_KEY:
        models += provider_models(
            "openrouter", OPENROUTER_API_KEY, [m.strip() for m in OPENROUTER_MODELS.split(",") if m.strip()]
        )
    return models


def ai_bot_models(bot: dict) -> list[Model]:
    provider = bot["provider"] if bot["provider"] in PROVIDERS else "custom"
    global_key = {"gemini": GEMINI_API_KEY, "openrouter": OPENROUTER_API_KEY}.get(provider, "")
    # Local OpenAI-compatible servers often need no key, but the client requires a non-empty one
    api_key = bot["api_key"] or global_key or "none"
    return provider_models(provider, api_key, model_names(bot), bot["base_url"], label=provider)


def build_models() -> tuple[list[Model], dict | None]:
    bot_id = os.getenv("AI_BOT", "")
    bot = get_ai_bot(bot_id) if bot_id else None
    if bot_id and bot is None:
        log.warning("AI bot %s no longer exists, using the default models", bot_id)
    models = ai_bot_models(bot) if bot else []
    if not bot or (bot["fallback"] and os.getenv("AI_BOT_ONLY") != "1"):
        models += default_models()
    if not models:
        raise SystemExit("No AI models configured. Set GEMINI_API_KEY and/or OPENROUTER_API_KEY, or pick an AI bot with models.")
    return models, bot


MODELS, AI_BOT = build_models()
TEMPERATURE = float(AI_BOT["temperature"]) if AI_BOT else 0.9
AI_BOT_NAME = AI_BOT["name"] if AI_BOT else "Default"


TYPING_CHARS_PER_SEC = float(os.getenv("TYPING_CHARS_PER_SEC", "15"))
TYPING_MAX_SECONDS = float(os.getenv("TYPING_MAX_SECONDS", "4"))


def typing_delay(text: str) -> float:
    speed = TYPING_CHARS_PER_SEC * random.uniform(0.8, 1.2)
    return min(0.3 + len(text) / speed, TYPING_MAX_SECONDS)


def clean(text: str) -> list[str]:
    text = re.sub(r"\*\*|__|`", "", text).strip()
    parts = [p.strip() for p in re.split(r"\n?\s*\|\|\s*\n?", text)]
    return [p for p in parts if p][:4]


async def complete(messages: list[dict], temperature: float) -> str:
    now = asyncio.get_running_loop().time()
    available = [m for m in MODELS if m.blocked_until <= now]
    # If everything is cooling down, still try them all rather than going silent
    for model in available or MODELS:
        try:
            resp = await model.client.chat.completions.create(
                model=model.name, messages=messages, temperature=temperature, max_tokens=1000
            )
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return content
            log.warning("%s returned an empty reply, trying next", model)
        except Exception as e:
            log.warning("%s failed (%s: %s), trying next", model, type(e).__name__, str(e)[:200])
            model.blocked_until = asyncio.get_running_loop().time() + PROVIDER_COOLDOWN_SECONDS
    raise RuntimeError("All LLM providers failed")


async def generate_reply(history: list[dict]) -> list[str]:
    content = await complete([{"role": "system", "content": build_system_prompt(PERSONA_NAME, PERSONA_DESCRIPTION)}, *history], temperature=TEMPERATURE)
    parts = clean(content)
    if not parts:
        raise RuntimeError("Empty reply")
    return parts
