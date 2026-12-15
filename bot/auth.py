import json
import time

import aiohttp

from bot import config

TOKEN_EXPIRES_AT = 0
BROADCASTER_TOKEN_EXPIRES_AT = 0
APP_ACCESS_TOKEN = None
APP_TOKEN_EXPIRES_AT = 0
TTG_REFRESH_URL = "https://twitchtokengenerator.com/api/v2/tokens/refresh"


async def get_app_access_token(force_refresh: bool = False) -> str | None:
    """Returns a cached App Access Token, refreshing only if missing or within 5 minutes of expiry."""
    global APP_ACCESS_TOKEN, APP_TOKEN_EXPIRES_AT

    if (
        not force_refresh
        and APP_ACCESS_TOKEN
        and time.time() < (APP_TOKEN_EXPIRES_AT - 300)
    ):
        return APP_ACCESS_TOKEN

    url = "https://id.twitch.tv/oauth2/token"
    payload = {
        "client_id": config.CLIENT_ID,
        "client_secret": config.CLIENT_SECRET,
        "grant_type": "client_credentials",
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=payload) as resp:
            if resp.status == 200:
                data = await resp.json()
                APP_ACCESS_TOKEN = data["access_token"]
                expires_in = data.get("expires_in", 3600)
                APP_TOKEN_EXPIRES_AT = time.time() + expires_in
                print(
                    f"[AUTH] Cached new App Access Token (valid for ~{expires_in // 86400} days)."
                )
                return APP_ACCESS_TOKEN

            body = await resp.text()
            print(f"[AUTH ERROR] App Access Token failed ({resp.status}): {body}")
            return None


async def refresh_oauth_token() -> str | None:
    """Requests a new bot access token from Twitch, sets expiration, and updates .env."""
    global TOKEN_EXPIRES_AT

    url = "https://id.twitch.tv/oauth2/token"
    payload = {
        "client_id": config.CLIENT_ID,
        "client_secret": config.CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": config.REFRESH_TOKEN,
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=payload) as resp:
            if resp.status == 200:
                data = await resp.json()

                config.BOT_TOKEN = data["access_token"]
                config.REFRESH_TOKEN = data.get("refresh_token", config.REFRESH_TOKEN)

                expires_in = data.get("expires_in", 14400)
                TOKEN_EXPIRES_AT = time.time() + expires_in

                config.update_env_file("BOT_TOKEN", config.BOT_TOKEN)
                config.update_env_file("REFRESH_TOKEN", config.REFRESH_TOKEN)

                print(
                    f"[AUTH] Successfully refreshed BOT_TOKEN! Valid for {expires_in // 60} minutes."
                )
                return config.BOT_TOKEN

            body = await resp.text()
            print(f"[AUTH ERROR] Bot token refresh failed ({resp.status}): {body}")
            return None


async def validate_or_refresh_token() -> str | None:
    """Validates current bot token with Twitch and updates TOKEN_EXPIRES_AT; refreshes if invalid."""
    global TOKEN_EXPIRES_AT

    if not config.BOT_TOKEN:
        print("[AUTH] No BOT_TOKEN found. Attempting refresh...")
        return await refresh_oauth_token()

    clean_token = config.BOT_TOKEN.replace("oauth:", "").strip()
    headers = {"Authorization": f"OAuth {clean_token}"}

    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://id.twitch.tv/oauth2/validate", headers=headers
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                expires_in = data.get("expires_in", 14400)
                if expires_in < 180:
                    print(
                        f"[AUTH] BOT_TOKEN expires in {expires_in}s; refreshing now..."
                    )
                    return await refresh_oauth_token()

                TOKEN_EXPIRES_AT = time.time() + expires_in
                print(
                    f"[AUTH] Current BOT_TOKEN is valid for {expires_in // 60} more minutes."
                )
                return config.BOT_TOKEN

            print("[AUTH] BOT_TOKEN expired or invalid. Refreshing token...")
            return await refresh_oauth_token()


async def get_valid_token() -> str | None:
    """Returns a valid bot OAuth token. Refreshes proactively 3 minutes before expiration."""
    if not config.BOT_TOKEN or time.time() >= (TOKEN_EXPIRES_AT - 180):
        print(
            "[AUTH] Bot token missing or expiring within 3 minutes. Validating/Refreshing..."
        )
        return await validate_or_refresh_token()

    return config.BOT_TOKEN


async def refresh_broadcaster_token() -> str | None:
    """Refreshes BROADCASTER_TOKEN via TwitchTokenGenerator v2 API (no client_secret required)."""
    global BROADCASTER_TOKEN_EXPIRES_AT

    if not config.BROADCASTER_REFRESH_TOKEN:
        print(
            "[AUTH WARNING] No BROADCASTER_REFRESH_TOKEN configured; redemption tracking disabled."
        )
        return None

    headers = {
        "Accept": "application/json, text/plain",
        "Content-Type": "application/json",
    }
    payload = {
        "refresh_token": config.BROADCASTER_REFRESH_TOKEN.strip(),
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(TTG_REFRESH_URL, headers=headers, json=payload) as resp:
            body = await resp.text()
            if resp.status == 200:
                try:
                    data = json.loads(body)
                except Exception as e:
                    print(
                        f"[AUTH ERROR] Failed to parse TTG refresh response: {e} | body={body}"
                    )
                    return None

                payload_data = (
                    data.get("data") if isinstance(data.get("data"), dict) else data
                )
                new_access = payload_data.get("access_token") or payload_data.get(
                    "token"
                )
                if not new_access:
                    print(
                        f"[AUTH ERROR] TTG refresh 200 but no access token found: {body}"
                    )
                    return None

                config.BROADCASTER_TOKEN = new_access
                new_refresh = payload_data.get("refresh_token")
                if new_refresh:
                    config.BROADCASTER_REFRESH_TOKEN = new_refresh

                expires_in = int(payload_data.get("expires_in") or 14400)
                BROADCASTER_TOKEN_EXPIRES_AT = time.time() + expires_in

                config.update_env_file("BROADCASTER_TOKEN", config.BROADCASTER_TOKEN)
                if new_refresh:
                    config.update_env_file(
                        "BROADCASTER_REFRESH_TOKEN", config.BROADCASTER_REFRESH_TOKEN
                    )

                print(
                    f"[AUTH] Successfully refreshed BROADCASTER_TOKEN via TTG! "
                    f"Valid for ~{expires_in // 60} minutes."
                )
                return config.BROADCASTER_TOKEN

            print(
                f"[AUTH ERROR] TTG broadcaster token refresh failed ({resp.status}): {body}"
            )
            return None


async def validate_or_refresh_broadcaster_token() -> str | None:
    """Validates broadcaster token with Twitch; refreshes if invalid and captures its Client ID."""
    global BROADCASTER_TOKEN_EXPIRES_AT

    if not config.BROADCASTER_TOKEN:
        refreshed = await refresh_broadcaster_token()
        if not refreshed:
            return None

    clean_token = config.BROADCASTER_TOKEN.replace("oauth:", "").strip()
    headers = {"Authorization": f"OAuth {clean_token}"}

    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://id.twitch.tv/oauth2/validate", headers=headers
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                expires_in = data.get("expires_in", 14400)
                detected_client_id = (data.get("client_id") or "").strip()

                if (
                    detected_client_id
                    and detected_client_id != config.BROADCASTER_CLIENT_ID
                ):
                    config.BROADCASTER_CLIENT_ID = detected_client_id
                    config.update_env_file(
                        "BROADCASTER_CLIENT_ID", config.BROADCASTER_CLIENT_ID
                    )
                    print(
                        f"[AUTH] Detected BROADCASTER_CLIENT_ID: {config.BROADCASTER_CLIENT_ID}"
                    )

                if expires_in < 180:
                    print(
                        f"[AUTH] BROADCASTER_TOKEN expires in {expires_in}s; refreshing now..."
                    )
                    refreshed = await refresh_broadcaster_token()
                    if refreshed and not config.BROADCASTER_CLIENT_ID:
                        return await validate_or_refresh_broadcaster_token()
                    return refreshed

                BROADCASTER_TOKEN_EXPIRES_AT = time.time() + expires_in
                print(
                    f"[AUTH] Current BROADCASTER_TOKEN is valid for {expires_in // 60} more minutes."
                )
                return config.BROADCASTER_TOKEN

            print("[AUTH] BROADCASTER_TOKEN expired or invalid. Refreshing token...")
            refreshed = await refresh_broadcaster_token()
            if refreshed and not config.BROADCASTER_CLIENT_ID:
                return await validate_or_refresh_broadcaster_token()
            return refreshed


async def get_valid_broadcaster_token() -> str | None:
    """Returns a valid broadcaster OAuth token (without 'oauth:' prefix), refreshing within 3 minutes of expiry."""
    if not config.BROADCASTER_TOKEN or time.time() >= (
        BROADCASTER_TOKEN_EXPIRES_AT - 180
    ):
        print(
            "[AUTH] Broadcaster token missing or expiring within 3 minutes. Validating/Refreshing..."
        )
        await validate_or_refresh_broadcaster_token()

    if not config.BROADCASTER_TOKEN:
        return None

    return config.BROADCASTER_TOKEN.replace("oauth:", "").strip()


async def fetch_user_ids_by_login(logins: list[str]) -> dict[str, str]:
    """Fetches numeric Twitch User IDs for a list of usernames."""
    if not logins:
        return {}

    token = await get_valid_token()
    clean_token = token.replace("oauth:", "")

    params = [("login", login.lower()) for login in logins]
    url = "https://api.twitch.tv/helix/users"
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, params=params) as resp:
            if resp.status == 200:
                data = await resp.json()
                return {
                    user["login"].lower(): user["id"] for user in data.get("data", [])
                }

            body = await resp.text()
            print(f"[ID RESOLVER ERROR] {resp.status}: {body}")
            return {}


async def init_global_twitch_ids():
    """Resolves and sets global BROADCASTER_USER_ID and BOT_USER_ID from logins."""
    print(
        f"[INIT] Resolving Twitch IDs for '{config.TARGET_CHANNEL}' and '{config.BOT_NICK}'..."
    )

    id_map = await fetch_user_ids_by_login([config.TARGET_CHANNEL, config.BOT_NICK])

    config.BROADCASTER_USER_ID = id_map.get(config.TARGET_CHANNEL)
    config.BOT_USER_ID = id_map.get(config.BOT_NICK)

    if not config.BROADCASTER_USER_ID or not config.BOT_USER_ID:
        raise RuntimeError(
            f"[FATAL] Failed to resolve Twitch IDs! "
            f"Broadcaster: {config.BROADCASTER_USER_ID}, Bot: {config.BOT_USER_ID}"
        )

    print("[INIT] Twitch IDs Resolved successfully!")
    print(
        f"       -> Broadcaster ({config.TARGET_CHANNEL}): {config.BROADCASTER_USER_ID}"
    )
    print(f"       -> Bot ({config.BOT_NICK}): {config.BOT_USER_ID}")
