import asyncio
import atexit
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

from dotenv import dotenv_values
from flask import Flask, jsonify, request, send_from_directory
from telethon import TelegramClient
from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from prompts import DEFAULT_STYLE, FORMAT_RULES, HONESTY_RULE, build_system_prompt, load_prompts, save_prompts

ROOT = Path(__file__).parent
ENV_PATH = ROOT / ".env"
ACCOUNTS_PATH = ROOT / "accounts.json"
PYTHON = sys.executable

# ---------------------------------------------------------------- global settings (.env)

SETTINGS = [
    # key, label, type, group, help
    ("PERSONA_NAME", "Name", "text", "Persona", "Default name for accounts that don't set their own."),
    ("PERSONA_DESCRIPTION", "Description", "textarea", "Persona",
     "Who you are: age, city, job, hobbies, how you text. Accounts can override this."),
    ("GEMINI_API_KEY", "Gemini API key", "secret", "AI models", "Primary provider."),
    ("GEMINI_MODELS", "Gemini models", "text", "AI models", "Comma-separated, tried in order."),
    ("OPENROUTER_API_KEY", "OpenRouter API key", "secret", "AI models", "Fallback when Gemini fails."),
    ("OPENROUTER_MODELS", "OpenRouter models", "text", "AI models", "Comma-separated, IDs ending in :free."),
    ("PROVIDER_COOLDOWN_SECONDS", "Cooldown after failure (s)", "number", "AI models",
     "How long a failed model is skipped."),
    ("HISTORY_LIMIT", "Messages of context", "number", "Behavior", "How many past messages the AI reads."),
    ("TYPING_CHARS_PER_SEC", "Typing speed (chars/s)", "number", "Behavior", "Fake typing speed."),
    ("TYPING_MAX_SECONDS", "Max typing time (s)", "number", "Behavior", "Longest 'typing…' per message."),
    ("TELEGRAM_API_ID", "API ID", "text", "Telegram API",
     "From my.telegram.org. One API ID works for all your Telegram accounts."),
    ("TELEGRAM_API_HASH", "API hash", "secret", "Telegram API", "From my.telegram.org."),
]
SETTING_TYPES = {key: kind for key, _, kind, _, _ in SETTINGS}


def read_env() -> dict[str, str]:
    return {k: v or "" for k, v in dotenv_values(ENV_PATH).items()} if ENV_PATH.exists() else {}


def format_value(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"[#\"'\\\n]|^\s|\s$", value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    return value


def write_env(updates: dict[str, str]) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    remaining = dict(updates)
    for i, line in enumerate(lines):
        match = re.match(r"^\s*([A-Z0-9_]+)\s*=", line)
        if match and match.group(1) in remaining:
            key = match.group(1)
            lines[i] = f"{key}={format_value(remaining.pop(key))}"
    lines += [f"{key}={format_value(value)}" for key, value in remaining.items()]
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- accounts (accounts.json)

ACCOUNT_DEFAULTS = {
    "label": "",
    "username": "",
    "autostart": False,
    "persona_name": "",
    "persona_description": "",
    # Telegram user accounts
    "session": "",
    "phone": "",
    "authorized": False,
    "allowed_chats": "",
    "ignored_chats": "",
    "reply_in_groups": False,
    "pause_minutes": 0,
    "delay_min": 1,
    "delay_max": 3,
    # bot accounts
    "bot_token": "",
    "group_reply_chance": 0.15,
}
EDITABLE = {
    "label": str, "autostart": bool, "persona_name": str, "persona_description": str,
    "allowed_chats": str, "ignored_chats": str, "reply_in_groups": bool,
    "pause_minutes": float, "delay_min": float, "delay_max": float, "group_reply_chance": float,
}
accounts_lock = threading.RLock()


def load_accounts() -> list[dict]:
    if ACCOUNTS_PATH.exists():
        try:
            data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
            return [{**ACCOUNT_DEFAULTS, **a} for a in data.get("accounts", [])]
        except (OSError, ValueError):
            pass
    return migrate_from_env()


def save_accounts(accounts: list[dict]) -> None:
    ACCOUNTS_PATH.write_text(json.dumps({"accounts": accounts}, ensure_ascii=False, indent=2), encoding="utf-8")


def migrate_from_env() -> list[dict]:
    """First run: turn the single-account .env setup into accounts."""
    env = read_env()
    accounts = []
    session = env.get("USERBOT_SESSION") or "userbot"
    if (ROOT / f"{session}.session").exists():
        accounts.append({
            **ACCOUNT_DEFAULTS,
            "id": new_id(), "type": "user", "label": "My account", "session": session, "authorized": True,
            "allowed_chats": env.get("USERBOT_ALLOWED_CHATS", ""),
            "ignored_chats": env.get("USERBOT_IGNORED_CHATS", ""),
            "reply_in_groups": env.get("USERBOT_REPLY_IN_GROUPS", "false").lower() == "true",
            "pause_minutes": to_number(env.get("USERBOT_PAUSE_MINUTES_AFTER_MANUAL"), 0),
            "delay_min": to_number(env.get("USERBOT_REPLY_DELAY_MIN"), 1),
            "delay_max": to_number(env.get("USERBOT_REPLY_DELAY_MAX"), 3),
        })
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if re.fullmatch(r"\d+:[\w-]{30,}", token):
        accounts.append({
            **ACCOUNT_DEFAULTS,
            "id": new_id(), "type": "bot", "label": "My bot", "bot_token": token,
            "group_reply_chance": to_number(env.get("GROUP_RANDOM_REPLY_CHANCE"), 0.15),
        })
    save_accounts(accounts)
    return accounts


def new_id() -> str:
    return secrets.token_hex(4)


def to_number(value, default):
    try:
        number = float(value)
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return default


def get_account(account_id: str) -> dict | None:
    return next((a for a in load_accounts() if a["id"] == account_id), None)


def update_account(account_id: str, **changes) -> dict | None:
    with accounts_lock:
        accounts = load_accounts()
        for a in accounts:
            if a["id"] == account_id:
                a.update(changes)
                save_accounts(accounts)
                return a
    return None


def public_account(a: dict) -> dict:
    data = {k: v for k, v in a.items() if k != "bot_token"}
    data["has_token"] = bool(a.get("bot_token"))
    if a["phone"]:
        data["phone"] = a["phone"][:4] + "•••" + a["phone"][-2:]
    runner = RUNNERS.get(a["id"])
    data["status"] = runner.status() if runner else {"running": False, "uptime": 0, "exit_code": None}
    return data


def account_env(a: dict) -> dict[str, str]:
    env = {}
    if a["persona_name"]:
        env["PERSONA_NAME"] = a["persona_name"]
    if a["persona_description"]:
        env["PERSONA_DESCRIPTION"] = a["persona_description"]
    if a["type"] == "user":
        env.update({
            "USERBOT_SESSION": a["session"],
            "USERBOT_ALLOWED_CHATS": a["allowed_chats"],
            "USERBOT_IGNORED_CHATS": a["ignored_chats"],
            "USERBOT_REPLY_IN_GROUPS": "true" if a["reply_in_groups"] else "false",
            "USERBOT_PAUSE_MINUTES_AFTER_MANUAL": str(a["pause_minutes"]),
            "USERBOT_REPLY_DELAY_MIN": str(a["delay_min"]),
            "USERBOT_REPLY_DELAY_MAX": str(a["delay_max"]),
        })
    else:
        env.update({
            "TELEGRAM_BOT_TOKEN": a["bot_token"],
            "GROUP_RANDOM_REPLY_CHANCE": str(a["group_reply_chance"]),
        })
    return env


# ---------------------------------------------------------------- processes

class Runner:
    def __init__(self, account_id: str):
        self.account_id = account_id
        self.proc: subprocess.Popen | None = None
        self.logs: deque[str] = deque(maxlen=1000)
        self.started_at = 0.0

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        account = get_account(self.account_id)
        if account is None:
            return
        script = "userbot.py" if account["type"] == "user" else "bot.py"
        self.logs.append(f"--- starting {script} ---")
        self.proc = subprocess.Popen(
            [PYTHON, "-u", script],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, **account_env(account), "PYTHONIOENCODING": "utf-8"},
        )
        self.started_at = time.time()
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            line = line.rstrip()
            self.logs.append(line)
            match = re.search(r"Logged in as @(\w+)|Bot username: @(\w+)", line)
            if match:
                update_account(self.account_id, username=match.group(1) or match.group(2))
        self.logs.append(f"--- stopped (exit code {proc.wait()}) ---")

    def stop(self) -> None:
        if not self.running:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def status(self) -> dict:
        return {
            "running": self.running,
            "uptime": int(time.time() - self.started_at) if self.running else 0,
            "exit_code": None if self.proc is None or self.running else self.proc.returncode,
        }


RUNNERS: dict[str, Runner] = {}


def runner_for(account_id: str) -> Runner:
    if account_id not in RUNNERS:
        RUNNERS[account_id] = Runner(account_id)
    return RUNNERS[account_id]


atexit.register(lambda: [r.stop() for r in RUNNERS.values()])

# ---------------------------------------------------------------- Telegram login (user accounts)

login_loop = asyncio.new_event_loop()
threading.Thread(target=login_loop.run_forever, daemon=True).start()
logins: dict[str, dict] = {}


def run_async(coro, timeout=60):
    return asyncio.run_coroutine_threadsafe(coro, login_loop).result(timeout)


def api_credentials() -> tuple[int, str]:
    env = read_env()
    api_id = to_number(env.get("TELEGRAM_API_ID"), 0)
    api_hash = env.get("TELEGRAM_API_HASH", "")
    if not api_id or not api_hash:
        raise ValueError("Set your Telegram API ID and API hash first (Accounts page → Telegram API).")
    return int(api_id), api_hash


async def login_send_code(account: dict, phone: str) -> None:
    await login_cancel(account["id"])
    api_id, api_hash = api_credentials()
    client = TelegramClient(str(ROOT / account["session"]), api_id, api_hash)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except BaseException:
        await client.disconnect()
        raise
    logins[account["id"]] = {"client": client, "phone": phone, "hash": sent.phone_code_hash}


async def login_finish(account_id: str, code: str = "", password: str = "") -> dict:
    state = logins.get(account_id)
    if state is None:
        raise ValueError("Login expired. Send the code again.")
    client = state["client"]
    try:
        if password:
            await client.sign_in(password=password)
        else:
            await client.sign_in(state["phone"], code, phone_code_hash=state["hash"])
    except (SessionPasswordNeededError, PhoneCodeInvalidError, PasswordHashInvalidError):
        raise  # the user can retry on the same connection
    except BaseException:
        await login_cancel(account_id)
        raise
    me = await client.get_me()
    await client.disconnect()
    logins.pop(account_id, None)
    return {"username": me.username or "", "name": " ".join(filter(None, [me.first_name, me.last_name]))}


async def login_cancel(account_id: str) -> None:
    state = logins.pop(account_id, None)
    if state:
        await state["client"].disconnect()


def check_bot_token(token: str) -> dict:
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=15) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError:
        raise ValueError("Telegram rejected this token. Copy it again from @BotFather.")
    except urllib.error.URLError:
        raise ValueError("Couldn't reach Telegram to check the token.")
    return data["result"]


# ---------------------------------------------------------------- web app

app = Flask(__name__, static_folder=None)


def error(message: str, code: int = 400):
    return jsonify({"error": message}), code


@app.get("/")
def index():
    return send_from_directory(ROOT / "dashboard", "index.html")


@app.get("/api/settings")
def get_settings():
    env = read_env()
    return jsonify([
        {
            "key": key, "label": label, "type": kind, "group": group, "help": help_text,
            "value": "" if kind == "secret" else env.get(key, ""),
            "is_set": bool(env.get(key)),
        }
        for key, label, kind, group, help_text in SETTINGS
    ])


@app.post("/api/settings")
def save_settings():
    data = request.get_json(force=True) or {}
    updates = {}
    for key, value in data.get("values", {}).items():
        kind = SETTING_TYPES.get(key)
        if kind is None:
            continue
        value = str(value).strip()
        if kind == "secret" and not value:
            continue  # empty secret field = keep the current value
        if kind == "number" and value and not re.fullmatch(r"-?\d+(\.\d+)?", value):
            return error(f"{key} must be a number")
        updates[key] = value
    write_env(updates)
    return jsonify({"saved": len(updates), "restarted": restart_running() if data.get("restart") else []})


def restart_running() -> list[str]:
    restarted = []
    for account_id, runner in RUNNERS.items():
        if runner.running:
            runner.stop()
            runner.start()
            restarted.append(account_id)
    return restarted


@app.get("/api/prompts")
def get_prompts():
    env = read_env()
    return jsonify({
        **load_prompts(),
        "default_style": DEFAULT_STYLE,
        "fixed_rules": [FORMAT_RULES, HONESTY_RULE],
        "preview": build_system_prompt(env.get("PERSONA_NAME", ""), env.get("PERSONA_DESCRIPTION", "")),
    })


@app.post("/api/prompts")
def set_prompts():
    data = request.get_json(force=True) or {}
    extra = []
    for p in data.get("extra", []):
        name = str(p.get("name", "")).strip()[:80]
        text = str(p.get("text", "")).strip()[:50000]
        if name or text:
            extra.append({"name": name, "text": text, "enabled": bool(p.get("enabled", True))})
    style = str(data.get("style", "")).strip()[:50000]
    save_prompts({"style": style if style and style != DEFAULT_STYLE.strip() else "", "extra": extra})
    return get_prompts()


@app.get("/api/accounts")
def list_accounts():
    return jsonify([public_account(a) for a in load_accounts()])


@app.post("/api/accounts")
def create_account():
    data = request.get_json(force=True) or {}
    kind = data.get("type")
    label = str(data.get("label", "")).strip()[:60]
    account = {**ACCOUNT_DEFAULTS, "id": new_id(), "type": kind, "label": label}
    if kind == "bot":
        token = str(data.get("bot_token", "")).strip()
        if not re.fullmatch(r"\d+:[\w-]{30,}", token):
            return error("That doesn't look like a bot token. It should look like 1234567890:AAH…")
        if any(a["bot_token"] == token for a in load_accounts()):
            return error("This bot is already added.")
        try:
            info = check_bot_token(token)
        except ValueError as e:
            return error(str(e))
        account.update(bot_token=token, username=info.get("username", ""), label=label or info.get("first_name", "Bot"))
    elif kind == "user":
        account.update(session=f"account_{account['id']}", label=label or "Telegram account")
    else:
        return error("Unknown account type")
    with accounts_lock:
        accounts = load_accounts()
        accounts.append(account)
        save_accounts(accounts)
    return jsonify(public_account(account))


@app.patch("/api/accounts/<account_id>")
def edit_account(account_id):
    data = request.get_json(force=True) or {}
    changes = {}
    for key, kind in EDITABLE.items():
        if key not in data:
            continue
        value = data[key]
        if kind is bool:
            changes[key] = bool(value)
        elif kind is float:
            number = to_number(value, None)
            if number is None or number < 0:
                return error(f"{key.replace('_', ' ')} must be a positive number")
            changes[key] = number
        else:
            changes[key] = str(value).strip()[:20000]
    account = update_account(account_id, **changes)
    if account is None:
        return error("Account not found", 404)
    restarted = False
    if data.get("restart") and account_id in RUNNERS and RUNNERS[account_id].running:
        RUNNERS[account_id].stop()
        RUNNERS[account_id].start()
        restarted = True
    return jsonify({**public_account(account), "restarted": restarted})


@app.delete("/api/accounts/<account_id>")
def delete_account(account_id):
    account = get_account(account_id)
    if account is None:
        return error("Account not found", 404)
    runner = RUNNERS.pop(account_id, None)
    if runner:
        runner.stop()
    run_async(login_cancel(account_id))
    if account["type"] == "user" and account["session"]:
        for suffix in (".session", ".session-journal"):
            try:
                (ROOT / f"{account['session']}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass  # still locked; it's harmless once the account is gone
    with accounts_lock:
        save_accounts([a for a in load_accounts() if a["id"] != account_id])
    return jsonify({"deleted": account_id})


@app.post("/api/accounts/<account_id>/<action>")
def control(account_id, action):
    account = get_account(account_id)
    if account is None:
        return error("Account not found", 404)
    if action not in ("start", "stop", "restart"):
        return error("Unknown action", 404)
    if action != "stop" and account["type"] == "user" and not account["authorized"]:
        return error("Log in to this account first.")
    runner = runner_for(account_id)
    if action in ("stop", "restart"):
        runner.stop()
    if action in ("start", "restart"):
        runner.start()
    return jsonify(public_account(account))


@app.post("/api/accounts/<account_id>/login")
def login(account_id):
    account = get_account(account_id)
    if account is None or account["type"] != "user":
        return error("Account not found", 404)
    data = request.get_json(force=True) or {}
    step = data.get("step")
    try:
        if step == "phone":
            phone = re.sub(r"[^\d+]", "", str(data.get("phone", "")))
            if not re.fullmatch(r"\+?\d{7,15}", phone):
                return error("Enter the phone number with country code, like +380…")
            if account_id in RUNNERS:
                RUNNERS[account_id].stop()
            run_async(login_send_code(account, phone))
            update_account(account_id, phone=phone)
            return jsonify({"next": "code"})
        if step in ("code", "password"):
            me = run_async(login_finish(
                account_id,
                code=re.sub(r"\D", "", str(data.get("code", ""))),
                password=str(data.get("password", "")) if step == "password" else "",
            ))
            update_account(account_id, authorized=True, username=me["username"],
                           label=account["label"] if account["label"] != "Telegram account" else me["name"] or account["label"])
            return jsonify({"next": "done", **me})
        if step == "cancel":
            run_async(login_cancel(account_id))
            return jsonify({"next": "cancelled"})
    except SessionPasswordNeededError:
        return jsonify({"next": "password"})
    except PhoneNumberInvalidError:
        return error("Telegram says this phone number is invalid.")
    except PhoneCodeInvalidError:
        return error("Wrong code. Check the code in your Telegram app and try again.")
    except PhoneCodeExpiredError:
        return error("The code expired. Send a new one.")
    except PasswordHashInvalidError:
        return jsonify({"next": "password", "error": "Wrong password, try again."})
    except ValueError as e:
        return error(str(e))
    except Exception as e:
        return error(f"{type(e).__name__}: {e}")
    return error("Unknown step")


@app.get("/api/accounts/<account_id>/logs")
def logs(account_id):
    runner = RUNNERS.get(account_id)
    return jsonify(list(runner.logs) if runner else [])


@app.get("/api/logs")
def all_logs():
    return jsonify({account_id: list(r.logs) for account_id, r in RUNNERS.items()})


@app.post("/api/test-models")
def test_models():
    try:
        result = subprocess.run(
            [PYTHON, "check_models.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        lines = [l for l in result.stdout.splitlines() if l.startswith(("OK", "FAIL"))]
        return jsonify(lines or result.stdout.splitlines()[-10:] or result.stderr.splitlines()[-10:])
    except subprocess.TimeoutExpired:
        return jsonify(["Timed out after 180 seconds"])


def autostart() -> None:
    for account in load_accounts():
        if account["autostart"] and (account["type"] == "bot" or account["authorized"]):
            runner_for(account["id"]).start()


if __name__ == "__main__":
    port = int(os.getenv("DASHBOARD_PORT", "8000"))
    autostart()
    print(f"Dashboard: http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
