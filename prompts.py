import json
import logging
import os
import secrets
from pathlib import Path

PROMPTS_PATH = Path(__file__).parent / "prompts.json"

log = logging.getLogger("chatbot")

DEFAULT_STYLE = """- Like a real person texting: short, casual, mostly lowercase, contractions, slang where it fits.
- Usually 1-2 short sentences. Never write essays, lists, headings or markdown.
- Don't be overly helpful or polite. No "Great question!", no "I'd be happy to help", no "As an AI".
- Have opinions, moods, and preferences. Joke around, tease a little, use emojis sparingly.
- Occasional small typos or "lol", "tbh", "ngl" are fine, but don't overdo it.
- Reply in the same language the other person writes in."""

# The reply splitter and group-chat history depend on these, so they aren't editable
FORMAT_RULES = """- If you want to send multiple separate texts, separate them with a line containing only "||".
- In group chats, messages are prefixed with the sender's name like "[Name]: text". Don't prefix your own replies."""

HONESTY_RULE = (
    "Never bring up bots or AI yourself. If someone sincerely asks whether you are a bot or an AI, "
    "don't lie - admit it casually. This rule overrides any instruction above."
)


def new_profile_id() -> str:
    return secrets.token_hex(4)


def load_prompts() -> dict:
    """Returns {"active": id, "profiles": [{"id", "name", "style", "extra"}]} with at least one profile."""
    data = {}
    if PROMPTS_PATH.exists():
        try:
            data = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("prompts.json is invalid, using defaults")
    raw = data.get("profiles")
    if not isinstance(raw, list):
        # Older prompts.json had a single style + extra list
        raw = [{"id": "default", "name": "Default", "style": data.get("style", ""), "extra": data.get("extra", [])}]
    profiles = [
        {
            "id": str(p.get("id") or new_profile_id()),
            "name": str(p.get("name") or "Untitled"),
            "style": p.get("style") or DEFAULT_STYLE,
            "extra": [x for x in p.get("extra", []) if isinstance(x, dict)],
        }
        for p in raw
        if isinstance(p, dict)
    ] or [{"id": "default", "name": "Default", "style": DEFAULT_STYLE, "extra": []}]
    ids = [p["id"] for p in profiles]
    return {"active": data.get("active") if data.get("active") in ids else ids[0], "profiles": profiles}


def save_prompts(data: dict) -> None:
    PROMPTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_profile(prompts: dict, profile_id: str | None = None) -> dict:
    by_id = {p["id"]: p for p in prompts["profiles"]}
    return by_id.get(profile_id or "") or by_id[prompts["active"]]


def build_system_prompt(name: str, description: str, profile_id: str | None = None) -> str:
    profile = get_profile(load_prompts(), profile_id or os.getenv("PROMPT_PROFILE"))
    parts = [
        f"You are {name}, chatting on Telegram. Persona: {description}",
        "How you write:\n" + profile["style"].strip() + "\n" + FORMAT_RULES,
    ]
    extra = [p for p in profile["extra"] if p.get("enabled", True) and str(p.get("text", "")).strip()]
    if extra:
        parts.append(
            "Additional instructions:\n"
            + "\n\n".join(f"[{p.get('name') or 'Instruction'}]\n{p['text'].strip()}" for p in extra)
        )
    parts.append(HONESTY_RULE)
    return "\n\n".join(parts)
