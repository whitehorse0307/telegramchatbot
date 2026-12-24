import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _chat_ref(value: str):
    value = value.strip()
    if not value:
        return None
    return int(value) if value.lstrip("-").isdigit() else value


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
_owner = os.getenv("OWNER_ID", "").strip()
if _owner and not _owner.isdigit():
    raise SystemExit(f"OWNER_ID must be your numeric Telegram ID (e.g. 123456789), not '{_owner}'. "
                     "Get it from @userinfobot.")
OWNER_ID = int(_owner or 0)
BACKUP_CHANNEL = _chat_ref(os.getenv("BACKUP_CHANNEL_ID", ""))
_api_id = os.getenv("API_ID", "").strip()
API_ID = int(_api_id) if _api_id.isdigit() else None
API_HASH = os.getenv("API_HASH", "").strip() or None
TZ = ZoneInfo(os.getenv("TIMEZONE", "UTC").strip() or "UTC")

if not BOT_TOKEN or not OWNER_ID:
    raise SystemExit("Set BOT_TOKEN and OWNER_ID in .env (copy .env.example to .env first).")
