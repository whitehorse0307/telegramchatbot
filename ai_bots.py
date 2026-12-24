import json
import logging
import secrets
from pathlib import Path

AI_BOTS_PATH = Path(__file__).parent / "ai_bots.json"

PROVIDERS = {
    # id: (label, base URL, timeout seconds)
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", 30),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", 45),
    "custom": ("OpenAI-compatible", "", 45),
}

BOT_DEFAULTS = {
    "name": "",
    "provider": "gemini",
    "base_url": "",
    "api_key": "",
    "models": "",
    "temperature": 0.9,
    "fallback": True,
}

log = logging.getLogger("chatbot")


def new_ai_bot_id() -> str:
    return secrets.token_hex(4)


def load_ai_bots() -> list[dict]:
    if not AI_BOTS_PATH.exists():
        return []
    try:
        data = json.loads(AI_BOTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("ai_bots.json is invalid, ignoring it")
        return []
    return [{**BOT_DEFAULTS, **b} for b in data.get("bots", []) if isinstance(b, dict) and b.get("id")]


def save_ai_bots(bots: list[dict]) -> None:
    AI_BOTS_PATH.write_text(json.dumps({"bots": bots}, ensure_ascii=False, indent=2), encoding="utf-8")


def get_ai_bot(bot_id: str) -> dict | None:
    return next((b for b in load_ai_bots() if b["id"] == bot_id), None)


def model_names(bot: dict) -> list[str]:
    return [m.strip() for m in bot["models"].split(",") if m.strip()]
