import os

from dotenv import load_dotenv, set_key

ENV_PATH = ".env"
REDEEMS_CONFIG_PATH = os.getenv("REDEEMS_CONFIG_PATH") or "redeems.yaml"
REDEEMS_LOG_PATH = os.getenv("REDEEMS_LOG_PATH") or "logs/redeems.jsonl"
load_dotenv(ENV_PATH)

CLIENT_ID = os.getenv("CLIENT_ID")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")

# Bot account tokens (for IRC, chat & whispers)
BOT_TOKEN = os.getenv("BOT_TOKEN")
REFRESH_TOKEN = os.getenv("REFRESH_TOKEN")

# Broadcaster account tokens (for Channel Point EventSub & reward management)
BROADCASTER_CLIENT_ID = (os.getenv("BROADCASTER_CLIENT_ID") or "").strip() or None
BROADCASTER_TOKEN = os.getenv("BROADCASTER_TOKEN")
BROADCASTER_REFRESH_TOKEN = os.getenv("BROADCASTER_REFRESH_TOKEN")

TARGET_CHANNEL = (os.getenv("TARGET_CHANNEL") or "toastyyvt").lower().strip("# ")
BOT_NICK = (os.getenv("BOT_USERNAME") or "CyberThePup").lower().strip("# ")

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
STARTUP_PAUSE_REWARD = (os.getenv("STARTUP_PAUSE_REWARD") or "").strip()
STREAM_SESSION_GRACE_SECONDS = int(os.getenv("STREAM_SESSION_GRACE_SECONDS") or 1800)

# Google Form / Sheet Logging Config
GOOGLE_FORM_ID = (os.getenv("GOOGLE_FORM_ID") or "").strip()
FORM_ENTRY_RAIDER_NAME = (os.getenv("FORM_ENTRY_RAIDER_NAME") or "").strip()
FORM_ENTRY_VIEWERS = (os.getenv("FORM_ENTRY_VIEWERS") or "").strip()
FORM_ENTRY_TWITCH_URL = (os.getenv("FORM_ENTRY_TWITCH_URL") or "").strip()
FORM_ENTRY_NOTES = (os.getenv("FORM_ENTRY_NOTES") or "").strip()

GOOGLE_FORM_ID_OUT = (os.getenv("GOOGLE_FORM_ID_OUT") or "").strip()
FORM_ENTRY_OUT_TARGET = (os.getenv("FORM_ENTRY_OUT_TARGET") or "").strip()
FORM_ENTRY_OUT_VIEWERS = (os.getenv("FORM_ENTRY_OUT_VIEWERS") or "").strip()
FORM_ENTRY_OUT_URL = (os.getenv("FORM_ENTRY_OUT_URL") or "").strip()
FORM_ENTRY_OUT_NOTES = (os.getenv("FORM_ENTRY_OUT_NOTES") or "").strip()

# Usernames allowed to manage Channel Point rewards & whisper commands (case-insensitive)
_env_redeem_users = [
    u.strip().lower().lstrip("@")
    for u in (os.getenv("REDEEMS_ALLOWED_USERS") or "").split(",")
    if u.strip()
]
REDEEMS_ALLOWED_USERS = _env_redeem_users or [
    "cyberthepup",
    "toastyyvt",
]

# Staged reward actions awaiting "$reward confirm" (keyed by lowercase username)
PENDING_REWARD_ACTIONS: dict[str, dict] = {}
REWARD_CONFIRM_TTL = 45

# Global Twitch User IDs (populated dynamically at launch by auth.init_global_twitch_ids)
BROADCASTER_USER_ID: str | None = None
BOT_USER_ID: str | None = None

# Web Config Dashboard (optional; enabled when WEB_REDIRECT_URI is set or WEB_ENABLED=true)
WEB_ENABLED = (os.getenv("WEB_ENABLED") or "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
WEB_HOST = (os.getenv("WEB_HOST") or "0.0.0.0").strip()
WEB_PORT = int(os.getenv("WEB_PORT") or 8080)
WEB_REDIRECT_URI = (os.getenv("WEB_REDIRECT_URI") or "").strip()
WEB_SESSION_SECRET = (os.getenv("WEB_SESSION_SECRET") or "").strip()


def update_env_file(key: str, value: str, env_path: str = ENV_PATH):
    """Persists updated keys back to .env on disk and process memory."""
    try:
        set_key(env_path, key, value, quote_mode="never")
        os.environ[key] = value
        print(f"[ENV SUCCESS] Persisted {key} to disk.")
    except Exception as e:
        print(f"[ENV ERROR] Failed to update {key} in {env_path}: {e}")


def get_broadcaster_client_id() -> str:
    """Returns the Client ID that owns BROADCASTER_TOKEN, falling back to CLIENT_ID."""
    return (
        BROADCASTER_CLIENT_ID
        or (os.getenv("BROADCASTER_CLIENT_ID") or "").strip()
        or CLIENT_ID
    )


def is_privileged_user(sender: str, tags: dict) -> bool:
    raw_badges = tags.get("badges", "")
    badge_names = {entry.split("/", 1)[0] for entry in raw_badges.split(",") if entry}
    is_mod = tags.get("mod") == "1" or bool(
        badge_names & {"broadcaster", "moderator", "lead_moderator"}
    )
    is_owner = sender.lower() in [BOT_NICK, TARGET_CHANNEL]
    return is_mod or is_owner


def is_allowed_to_manage_redeems(sender: str) -> bool:
    return sender.lower().lstrip("@") in {
        u.lower().lstrip("@") for u in REDEEMS_ALLOWED_USERS
    }
