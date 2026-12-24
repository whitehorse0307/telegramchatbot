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

import segno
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

from ai_bots import BOT_DEFAULTS, PROVIDERS, get_ai_bot, load_ai_bots, new_ai_bot_id, save_ai_bots
from prompts import (
    DEFAULT_STYLE,
    FORMAT_RULES,
    HONESTY_RULE,
    build_system_prompt,
    load_prompts,
    new_profile_id,
    save_prompts,
)

ROOT = Path(__file__).parent
ENV_PATH = ROOT / ".env"
ACCOUNTS_PATH = ROOT / "accounts.json"
PYTHON = sys.executable
WHATSAPP_DB_SUFFIXES = (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal")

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
    "prompt_profile": "",
    "ai_bot": "",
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
    # channel admin bot: a separate project folder with its own main.py, .env and .venv
    "project_dir": "",
}
CHANNEL_BOT_DIR = ROOT / "Telegram bot"
EDITABLE = {
    "label": str, "autostart": bool, "persona_name": str, "persona_description": str, "prompt_profile": str,
    "ai_bot": str, "allowed_chats": str, "ignored_chats": str, "reply_in_groups": bool,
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


def project_path(project_dir: str) -> Path:
    """Channel bot folders inside ROOT are stored relative to it, so moving the whole project keeps working."""
    path = Path(project_dir or CHANNEL_BOT_DIR)
    path = path if path.is_absolute() else ROOT / path
    if not (path / "main.py").is_file() and (ROOT / path.name / "main.py").is_file():
        path = ROOT / path.name  # the folder was moved into this project
    return path.resolve()


def stored_project_dir(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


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
    if a["type"] == "channel":
        data["project_path"] = str(project_path(a["project_dir"]))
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
    env["PROMPT_PROFILE"] = a["prompt_profile"]
    env["AI_BOT"] = a["ai_bot"]
    if a["type"] in ("user", "whatsapp"):
        env.update({
            "USERBOT_SESSION": a["session"],
            "WHATSAPP_SESSION": a["session"],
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
        self.qr: str | None = None
        self.pair_phone = ""
        self.pair_code: str | None = None
        self.pair_error: str | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        account = get_account(self.account_id)
        if account is None:
            return
        self.qr = self.pair_code = self.pair_error = None
        if account["type"] == "channel":
            project = project_path(account["project_dir"])
            if not (project / "main.py").is_file():
                self.logs.append(f"--- can't start: no main.py in {project} ---")
                return
            venv_python = project / ".venv" / "Scripts" / "python.exe"
            python, script, cwd = (str(venv_python) if venv_python.exists() else PYTHON), "main.py", project
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        else:
            python, cwd = PYTHON, ROOT
            script = {"user": "userbot.py", "whatsapp": "whatsapp_bot.py"}.get(account["type"], "bot.py")
            extra_env = {"WHATSAPP_PAIR_PHONE": self.pair_phone} if self.pair_phone else {}
            env = {**os.environ, **account_env(account), **extra_env, "PYTHONIOENCODING": "utf-8"}
        self.pair_phone = ""
        self.logs.append(f"--- starting {script} ---")
        self.proc = subprocess.Popen(
            [python, "-u", script],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.started_at = time.time()
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith("WA_QR "):
                self.qr = line[6:]
                continue
            if line.startswith("WA_PAIRCODE "):
                self.pair_code = line[12:]
                continue
            if line.startswith("WA_PAIR_ERROR "):
                self.pair_error = line[14:]
            self.logs.append(line)
            match = re.search(r"Logged in as @(\w+)|Bot username: @(\w+)|Bot @(\w+) is running", line)
            if match:
                update_account(self.account_id, username=next(g for g in match.groups() if g))
            match = re.search(r"WhatsApp connected as (\+\d+)", line)
            if match:
                self.qr = None
                update_account(self.account_id, username="", phone=match.group(1), authorized=True)
            if line == "WA_LOGGED_OUT":
                update_account(self.account_id, authorized=False)
        self.qr = None
        self.logs.append(f"--- stopped (exit code {proc.wait()}) ---")

    def stop(self) -> None:
        if not self.running:
            return
        if os.name == "nt":
            # A venv's python.exe is a launcher that spawns the real interpreter; kill the whole tree
            # or the child keeps polling Telegram and the next start hits a getUpdates conflict.
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
        else:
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
    prompts = load_prompts()
    name, description = env.get("PERSONA_NAME", ""), env.get("PERSONA_DESCRIPTION", "")
    return jsonify({
        **prompts,
        "default_style": DEFAULT_STYLE,
        "fixed_rules": [FORMAT_RULES, HONESTY_RULE],
        "previews": {p["id"]: build_system_prompt(name, description, p["id"]) for p in prompts["profiles"]},
    })


@app.post("/api/prompts")
def set_prompts():
    data = request.get_json(force=True) or {}
    profiles, seen = [], set()
    for raw in data.get("profiles", []):
        profile_id = re.sub(r"[^\w-]", "", str(raw.get("id", "")))[:32] or new_profile_id()
        if profile_id in seen:
            profile_id = new_profile_id()
        seen.add(profile_id)
        extra = []
        for p in raw.get("extra", []):
            name = str(p.get("name", "")).strip()[:80]
            text = str(p.get("text", "")).strip()[:50000]
            if name or text:
                extra.append({"name": name, "text": text, "enabled": bool(p.get("enabled", True))})
        style = str(raw.get("style", "")).strip()[:50000]
        profiles.append({
            "id": profile_id,
            "name": str(raw.get("name", "")).strip()[:80] or "Untitled",
            "style": style if style and style != DEFAULT_STYLE.strip() else "",
            "extra": extra,
        })
    if not profiles:
        return error("Keep at least one prompt profile.")
    active = str(data.get("active", ""))
    save_prompts({"active": active if active in seen else profiles[0]["id"], "profiles": profiles})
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
    elif kind == "whatsapp":
        account.update(session=f"whatsapp_{account['id']}", label=label or "WhatsApp")
    elif kind == "channel":
        project = project_path(str(data.get("project_dir", "")).strip().strip('"'))
        if not (project / "main.py").is_file():
            return error(f"No main.py found in {project}")
        if any(project_path(a["project_dir"]) == project for a in load_accounts() if a["type"] == "channel"):
            return error("This channel bot is already added.")
        token = (dotenv_values(project / ".env").get("BOT_TOKEN") or "") if (project / ".env").exists() else ""
        username = ""
        if token:
            try:
                username = check_bot_token(token).get("username", "")
            except ValueError:
                pass
        account.update(project_dir=stored_project_dir(project), authorized=True, username=username,
                       label=label or "Channel admin bot")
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
    if changes.get("ai_bot") and get_ai_bot(changes["ai_bot"]) is None:
        return error("That AI bot no longer exists.")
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
    if account["type"] in ("user", "whatsapp") and account["session"]:
        suffixes = (".session", ".session-journal") if account["type"] == "user" else WHATSAPP_DB_SUFFIXES
        for suffix in suffixes:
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
    if action != "stop" and account["type"] in ("user", "whatsapp") and not account["authorized"]:
        return error("Log in to this account first.")
    runner = runner_for(account_id)
    if action in ("stop", "restart"):
        runner.stop()
    if action in ("start", "restart"):
        runner.start()
    return jsonify(public_account(account))


@app.post("/api/accounts/<account_id>/whatsapp-link")
def whatsapp_link(account_id):
    account = get_account(account_id)
    if account is None or account["type"] != "whatsapp":
        return error("Account not found", 404)
    data = request.get_json(force=True) or {}
    runner = runner_for(account_id)
    if data.get("cancel"):
        if not account["authorized"]:
            runner.stop()
        return jsonify({"cancelled": True})
    if account["authorized"]:
        return error("This WhatsApp is already linked.")
    phone = re.sub(r"\D", "", str(data.get("phone", "")))
    if data.get("phone") is not None and not re.fullmatch(r"\d{7,15}", phone):
        return error("Enter the WhatsApp phone number with country code, like +380…")
    runner.stop()
    runner.pair_phone = phone
    for suffix in WHATSAPP_DB_SUFFIXES:
        try:
            (ROOT / f"{account['session']}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass
    runner.start()
    return jsonify({"started": True})


@app.get("/api/accounts/<account_id>/whatsapp-link")
def whatsapp_link_status(account_id):
    account = get_account(account_id)
    if account is None or account["type"] != "whatsapp":
        return error("Account not found", 404)
    runner = RUNNERS.get(account_id)
    if account["authorized"]:
        state = "linked"
    elif runner and runner.running:
        state = "qr" if runner.qr else "starting"
    else:
        state = "stopped"
    qr = segno.make_qr(runner.qr).svg_data_uri(scale=6, border=2) if state == "qr" else None
    return jsonify({
        "state": state, "qr": qr, "phone": account["phone"],
        "code": runner.pair_code if runner else None, "code_error": runner.pair_error if runner else None,
        "logs": list(runner.logs)[-5:] if runner else [],
    })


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
    return jsonify(run_model_check({"AI_BOT": ""}))


def run_model_check(extra_env: dict[str, str]) -> list[str]:
    try:
        result = subprocess.run(
            [PYTHON, "check_models.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", **extra_env},
        )
        lines = [l for l in result.stdout.splitlines() if l.startswith(("OK", "FAIL"))]
        return lines or result.stdout.splitlines()[-10:] or result.stderr.splitlines()[-10:]
    except subprocess.TimeoutExpired:
        return ["Timed out after 180 seconds"]


# ---------------------------------------------------------------- AI bots (ai_bots.json)

def public_ai_bot(b: dict) -> dict:
    data = {k: v for k, v in b.items() if k != "api_key"}
    data["has_key"] = bool(b["api_key"])
    data["key_hint"] = b["api_key"][-4:] if len(b["api_key"]) >= 12 else ""
    return data


def clean_ai_bot(data: dict, current: dict) -> dict:
    bot = {**BOT_DEFAULTS, **current}
    if "name" in data:
        bot["name"] = str(data["name"]).strip()[:60]
    if "provider" in data:
        bot["provider"] = str(data["provider"])
    if "base_url" in data:
        bot["base_url"] = str(data["base_url"]).strip()[:300]
    if "models" in data:
        names = [m.strip() for m in re.split(r"[,\n]", str(data["models"])) if m.strip()]
        bot["models"] = ", ".join(dict.fromkeys(names))[:2000]
    if data.get("clear_key") or bot["provider"] != current.get("provider", bot["provider"]):
        bot["api_key"] = ""
    if str(data.get("api_key", "")).strip():
        bot["api_key"] = str(data["api_key"]).strip()[:500]
    if "temperature" in data:
        bot["temperature"] = to_number(data["temperature"], None)
    if "fallback" in data:
        bot["fallback"] = bool(data["fallback"])

    if not bot["name"]:
        raise ValueError("Give the AI bot a name.")
    if bot["provider"] not in PROVIDERS:
        raise ValueError("Unknown provider.")
    if bot["provider"] == "custom":
        if not re.fullmatch(r"https?://\S+", bot["base_url"]):
            raise ValueError("Enter the API base URL, e.g. https://api.openai.com/v1")
    else:
        bot["base_url"] = ""
    if not bot["models"]:
        raise ValueError("Add at least one model.")
    if bot["temperature"] is None or not 0 <= bot["temperature"] <= 2:
        raise ValueError("Creativity must be between 0 and 2.")
    return bot


def restart_accounts_using(bot_id: str) -> list[str]:
    restarted = []
    for a in load_accounts():
        runner = RUNNERS.get(a["id"])
        if a["ai_bot"] == bot_id and runner and runner.running:
            runner.stop()
            runner.start()
            restarted.append(a["id"])
    return restarted


@app.get("/api/ai-bots")
def list_ai_bots():
    return jsonify({
        "bots": [public_ai_bot(b) for b in load_ai_bots()],
        "providers": {k: label for k, (label, _, _) in PROVIDERS.items()},
    })


@app.post("/api/ai-bots")
def create_ai_bot():
    data = request.get_json(force=True) or {}
    try:
        bot = {"id": new_ai_bot_id(), **clean_ai_bot(data, {})}
    except ValueError as e:
        return error(str(e))
    save_ai_bots([*load_ai_bots(), bot])
    return jsonify(public_ai_bot(bot))


@app.patch("/api/ai-bots/<bot_id>")
def edit_ai_bot(bot_id):
    data = request.get_json(force=True) or {}
    bots = load_ai_bots()
    index = next((i for i, b in enumerate(bots) if b["id"] == bot_id), None)
    if index is None:
        return error("AI bot not found", 404)
    try:
        bots[index] = {**clean_ai_bot(data, bots[index]), "id": bot_id}
    except ValueError as e:
        return error(str(e))
    save_ai_bots(bots)
    restarted = restart_accounts_using(bot_id) if data.get("restart") else []
    return jsonify({**public_ai_bot(bots[index]), "restarted": restarted})


@app.delete("/api/ai-bots/<bot_id>")
def delete_ai_bot(bot_id):
    bots = load_ai_bots()
    if not any(b["id"] == bot_id for b in bots):
        return error("AI bot not found", 404)
    save_ai_bots([b for b in bots if b["id"] != bot_id])
    with accounts_lock:
        accounts = load_accounts()
        for a in accounts:
            if a["ai_bot"] == bot_id:
                a["ai_bot"] = ""
        save_accounts(accounts)
    return jsonify({"ok": True})


@app.post("/api/ai-bots/<bot_id>/test")
def test_ai_bot(bot_id):
    if get_ai_bot(bot_id) is None:
        return error("AI bot not found", 404)
    return jsonify(run_model_check({"AI_BOT": bot_id, "AI_BOT_ONLY": "1"}))


def autostart() -> None:
    for account in load_accounts():
        if account["autostart"] and (account["type"] == "bot" or account["authorized"]):
            runner_for(account["id"]).start()


if __name__ == "__main__":
    port = int(os.getenv("DASHBOARD_PORT", "8000"))
    autostart()
    print(f"Dashboard: http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
