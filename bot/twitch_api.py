import time

import aiohttp

from bot import config
from bot.auth import (
    get_app_access_token,
    get_valid_broadcaster_token,
    get_valid_token,
    refresh_oauth_token,
    validate_or_refresh_broadcaster_token,
)


async def get_stream_info(username: str) -> tuple[str | None, str, str]:
    token = await get_valid_token()
    clean_token = token.replace("oauth:", "")
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://api.twitch.tv/helix/users",
            params={"login": username},
            headers=headers,
        ) as resp:
            if resp.status != 200:
                return None, "Variety", ""

            user_data = await resp.json()
            if not user_data.get("data"):
                return None, "Variety", ""

            user_id = user_data["data"][0]["id"]
            bio = user_data["data"][0]["description"]

        async with session.get(
            "https://api.twitch.tv/helix/channels",
            params={"broadcaster_id": user_id},
            headers=headers,
        ) as resp:
            game_name = "Variety"
            if resp.status == 200:
                chan_data = await resp.json()
                if chan_data.get("data"):
                    game_name = chan_data["data"][0].get("game_name") or "Variety"

        return user_id, game_name, bio


async def get_current_stream(username: str) -> dict | None:
    token = await get_valid_token()
    clean_token = token.replace("oauth:", "")
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            "https://api.twitch.tv/helix/streams",
            params={"user_login": username},
            headers=headers,
        ) as resp,
    ):
        if resp.status == 401:
            new_token = await refresh_oauth_token()
            if new_token:
                headers["Authorization"] = f"Bearer {new_token.replace('oauth:', '')}"
                async with session.get(
                    "https://api.twitch.tv/helix/streams",
                    params={"user_login": username},
                    headers=headers,
                ) as retry_resp:
                    if retry_resp.status == 200:
                        data = await retry_resp.json()
                        return data["data"][0] if data.get("data") else None
            return None

        if resp.status != 200:
            return None

        data = await resp.json()
        return data["data"][0] if data.get("data") else None


async def get_channel_chat_modes(
    broadcaster_id: str, session: aiohttp.ClientSession | None = None
) -> list[str]:
    """Fetches followers-only and subscribers-only status via GET /helix/chat/settings."""
    if not broadcaster_id:
        return []

    token = await get_valid_token()
    clean_token = token.replace("oauth:", "").strip()
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }
    url = "https://api.twitch.tv/helix/chat/settings"
    params = {"broadcaster_id": str(broadcaster_id)}

    async def _fetch(sess: aiohttp.ClientSession) -> list[str]:
        async with sess.get(url, headers=headers, params=params) as resp:
            if resp.status != 200:
                return []
            items = (await resp.json()).get("data", [])
            if not items:
                return []
            settings = items[0]
            modes: list[str] = []
            if settings.get("subscriber_mode"):
                modes.append("subs-only")
            if settings.get("follower_mode"):
                dur = settings.get("follower_mode_duration")
                if dur and int(dur) > 0:
                    modes.append(f"followers-only ({int(dur)}m)")
                else:
                    modes.append("followers-only")
            return modes

    if session is not None:
        return await _fetch(session)

    async with aiohttp.ClientSession() as new_session:
        return await _fetch(new_session)


async def get_subscriber_status(
    session: aiohttp.ClientSession,
    client_id: str | None = None,
    broadcaster_id: str | None = None,
    user_id: str | None = None,
) -> tuple[bool, str | None]:
    """Checks whether user_id is subscribed to broadcaster_id."""
    if not broadcaster_id or not user_id:
        return False, None

    if str(user_id) == str(broadcaster_id):
        return True, "3000"

    token = await get_valid_broadcaster_token()
    if not token:
        print(
            "[SUB CHECK] No valid broadcaster token available; defaulting to non-sub."
        )
        return False, None

    req_client_id = config.get_broadcaster_client_id() or client_id or config.CLIENT_ID
    url = "https://api.twitch.tv/helix/subscriptions"
    headers = {
        "Client-ID": req_client_id,
        "Authorization": f"Bearer {token}",
    }
    params = {
        "broadcaster_id": str(broadcaster_id),
        "user_id": str(user_id),
    }

    async with session.get(url, headers=headers, params=params) as resp:
        if resp.status == 200:
            data = await resp.json()
            entries = data.get("data", [])
            if entries:
                return True, str(entries[0].get("tier") or "1000")
            return False, None

        if resp.status == 404:
            return False, None

        body = await resp.text()
        print(f"[SUB CHECK ERROR] ({resp.status}): {body}")
        return False, None


async def send_announcement(
    broadcaster_id: str, moderator_id: str, message_text: str, color: str = "orange"
) -> bool:
    token = await get_valid_token()
    clean_token = token.replace("oauth:", "")
    url = (
        "https://api.twitch.tv/helix/chat/announcements"
        f"?broadcaster_id={broadcaster_id}"
        f"&moderator_id={moderator_id}"
    )
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
        "Content-Type": "application/json",
    }
    payload = {"message": message_text, "color": color}

    async with (
        aiohttp.ClientSession() as session,
        session.post(url, headers=headers, json=payload) as resp,
    ):
        if resp.status == 204:
            print("[API SUCCESS] Announcement banner sent!")
            return True

        err_body = await resp.text()
        print(f"[API ERROR] Announcement failed ({resp.status}): {err_body}")
        return False


async def send_native_shoutout(to_broadcaster_id: str) -> bool:
    if (
        not config.BROADCASTER_USER_ID
        or not config.BOT_USER_ID
        or not to_broadcaster_id
    ):
        return False

    token = await get_valid_token()
    clean_token = token.replace("oauth:", "")
    url = "https://api.twitch.tv/helix/chat/shoutouts"
    params = {
        "from_broadcaster_id": str(config.BROADCASTER_USER_ID),
        "to_broadcaster_id": str(to_broadcaster_id),
        "moderator_id": str(config.BOT_USER_ID),
    }
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, params=params, headers=headers) as resp:
            if resp.status == 204:
                print(
                    f"[SHOUTOUT SUCCESS] Native Twitch shoutout sent for user ID {to_broadcaster_id}!"
                )
                return True
            if resp.status == 400:
                body = await resp.text()
                print(
                    f"[SHOUTOUT SKIPPED] Channel offline or invalid target (400): {body}"
                )
                return False
            if resp.status == 429:
                print(
                    "[SHOUTOUT COOLDOWN] Twitch shoutout rate limit / cooldown active (429)."
                )
                return False

            body = await resp.text()
            print(f"[SHOUTOUT ERROR] ({resp.status}): {body}")
            return False


async def send_whisper(to_user_id: str, message_text: str) -> bool:
    """Sends a Twitch whisper from BOT_USER_ID via Helix API."""
    if (
        not config.BOT_USER_ID
        or not to_user_id
        or str(to_user_id) == str(config.BOT_USER_ID)
    ):
        return False

    token = await get_valid_token()
    clean_token = token.replace("oauth:", "").strip()
    url = "https://api.twitch.tv/helix/whispers"
    params = {
        "from_user_id": str(config.BOT_USER_ID),
        "to_user_id": str(to_user_id),
    }
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
        "Content-Type": "application/json",
    }
    payload = {"message": message_text[:500]}

    async with aiohttp.ClientSession() as session, session.post(
        url, params=params, headers=headers, json=payload
    ) as resp:
        if resp.status == 204:
            print(f"[WHISPER SUCCESS] Sent reply to user ID {to_user_id}")
            return True
        body = await resp.text()
        print(f"[WHISPER ERROR] ({resp.status}): {body}")
        return False


async def send_chat(writer, message: str):
    """Sends a message to the configured Twitch channel over IRC."""
    payload = f"PRIVMSG #{config.TARGET_CHANNEL} :{message}\r\n"
    writer.write(payload.encode("utf-8"))
    await writer.drain()


async def send_chat_as_bot(message_text: str, writer=None, reply_fn=None) -> bool:
    """
    Sends a message via Helix Chat API using an App Access Token (Bot Badge).
    If reply_fn is provided (e.g. from a whisper), routes the reply there instead.
    """
    if reply_fn is not None:
        await reply_fn(message_text)
        return True

    if not config.BROADCASTER_USER_ID or not config.BOT_USER_ID:
        print("[CHAT ERROR] Global Twitch IDs are not initialized!")
        return False

    token = await get_app_access_token()
    if not token:
        if writer:
            await send_chat(writer, message_text)
        return False

    url = "https://api.twitch.tv/helix/chat/messages"
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "broadcaster_id": str(config.BROADCASTER_USER_ID),
        "sender_id": str(config.BOT_USER_ID),
        "message": message_text,
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.status == 200:
                print(f"[CHAT API (BOT BADGE)] Sent: {message_text}")
                return True

            body = await resp.text()
            print(f"[CHAT ERROR] {resp.status}: {body}")
            if writer:
                print("[CHAT FALLBACK] Sending via IRC...")
                await send_chat(writer, message_text)
            return False


_cached_mod_ids: set[str] = set()
_cached_mods_expires_at: float = 0.0


async def is_channel_moderator_or_higher(user_id: str, user_login: str = "") -> bool:
    """
    Returns True if user_id is the broadcaster, the bot, in REDEEMS_ALLOWED_USERS,
    or a current channel moderator (cached for 5 minutes via GET /helix/moderation/moderators).
    """
    global _cached_mod_ids, _cached_mods_expires_at

    uid = str(user_id or "").strip()
    login = (user_login or "").strip().lower().lstrip("@")

    if not uid and not login:
        return False

    if uid and uid in {
        str(config.BROADCASTER_USER_ID or ""),
        str(config.BOT_USER_ID or ""),
    }:
        return True
    if login and (
        login in {config.TARGET_CHANNEL, config.BOT_NICK}
        or config.is_allowed_to_manage_redeems(login)
    ):
        return True

    now = time.time()
    if now >= _cached_mods_expires_at:
        token = await validate_or_refresh_broadcaster_token()
        if token and config.BROADCASTER_USER_ID:
            clean_token = token.replace("oauth:", "").strip()
            headers = {
                "Client-ID": config.get_broadcaster_client_id(),
                "Authorization": f"Bearer {clean_token}",
            }
            fetched_ids: set[str] = set()
            cursor = None
            try:
                async with aiohttp.ClientSession() as session:
                    while True:
                        params = {
                            "broadcaster_id": str(config.BROADCASTER_USER_ID),
                            "first": "100",
                        }
                        if cursor:
                            params["after"] = cursor
                        async with session.get(
                            "https://api.twitch.tv/helix/moderation/moderators",
                            headers=headers,
                            params=params,
                        ) as resp:
                            if resp.status != 200:
                                body = await resp.text()
                                print(
                                    f"[MODS CACHE WARNING] Failed to fetch moderators ({resp.status}): {body}"
                                )
                                break
                            payload = await resp.json()
                            for entry in payload.get("data", []):
                                if entry.get("user_id"):
                                    fetched_ids.add(str(entry["user_id"]))
                            cursor = (payload.get("pagination") or {}).get("cursor")
                            if not cursor:
                                break
                if fetched_ids or not _cached_mod_ids:
                    _cached_mod_ids = fetched_ids
                _cached_mods_expires_at = now + 300
            except Exception as e:
                print(f"[MODS CACHE ERROR] {type(e).__name__}: {e}")

    return uid in _cached_mod_ids
