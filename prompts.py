import json
import logging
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


def load_prompts() -> dict:
    data = {}
    if PROMPTS_PATH.exists():
        try:
            data = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("prompts.json is invalid, using defaults")
    return {
        "style": data.get("style") or DEFAULT_STYLE,
        "extra": [p for p in data.get("extra", []) if isinstance(p, dict)],
    }


def save_prompts(data: dict) -> None:
    PROMPTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build_system_prompt(name: str, description: str) -> str:
    prompts = load_prompts()
    parts = [
        f"You are {name}, chatting on Telegram. Persona: {description}",
        "How you write:\n" + prompts["style"].strip() + "\n" + FORMAT_RULES,
    ]
    extra = [p for p in prompts["extra"] if p.get("enabled", True) and str(p.get("text", "")).strip()]
    if extra:
        parts.append(
            "Additional instructions:\n"
            + "\n\n".join(f"[{p.get('name') or 'Instruction'}]\n{p['text'].strip()}" for p in extra)
        )
    parts.append(HONESTY_RULE)
    return "\n\n".join(parts)
