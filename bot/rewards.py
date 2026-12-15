import json
import re

import aiohttp

from bot import config
from bot.auth import get_valid_broadcaster_token


def _reward_headers() -> tuple[str, dict] | tuple[None, None]:
    target_id = str(config.BROADCASTER_USER_ID or "")
    req_client_id = config.get_broadcaster_client_id()
    if not target_id or not req_client_id:
        return None, None
    return target_id, {
        "Client-ID": req_client_id,
        "Content-Type": "application/json",
    }


async def find_custom_reward(title: str) -> dict | None:
    """Fetches a custom reward on the channel by case-insensitive title."""
    target_id, base_headers = _reward_headers()
    token = await get_valid_broadcaster_token()
    if not target_id or not token:
        return None

    headers = {**base_headers, "Authorization": f"Bearer {token}"}
    url = "https://api.twitch.tv/helix/channel_points/custom_rewards"

    async with aiohttp.ClientSession() as session, session.get(
        url, headers=headers, params={"broadcaster_id": target_id}
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            print(f"[REWARD LOOKUP ERROR] ({resp.status}): {body}")
            return None
        rewards = (await resp.json()).get("data", [])

    return next(
        (
            r
            for r in rewards
            if (r.get("title") or "").strip().lower() == title.strip().lower()
        ),
        None,
    )


async def create_custom_reward(payload: dict) -> tuple[bool, str]:
    """Creates a new custom reward owned by BROADCASTER_CLIENT_ID."""
    target_id, base_headers = _reward_headers()
    token = await get_valid_broadcaster_token()
    if not target_id or not token:
        return False, "Missing broadcaster ID or token."

    create_body = dict(payload)
    initial_paused = create_body.pop("is_paused", None)

    headers = {**base_headers, "Authorization": f"Bearer {token}"}
    url = "https://api.twitch.tv/helix/channel_points/custom_rewards"

    async with (
        aiohttp.ClientSession() as session,
        session.post(
            url, headers=headers, params={"broadcaster_id": target_id}, json=create_body
        ) as resp,
    ):
        body = await resp.text()
        if resp.status != 200:
            return False, f"Twitch rejected create ({resp.status}): {body}"
        created = json.loads(body).get("data", [{}])[0]

    if initial_paused is True and created.get("id"):
        await update_custom_reward(
            created["id"], created.get("title", ""), {"is_paused": True}
        )

    return True, f"Created '{created.get('title')}' (cost: {created.get('cost')})."


async def clone_custom_reward(title: str, suffix: str = " (Bot)") -> tuple[bool, str]:
    """Clones an existing custom reward with a suffix so the bot owns its Client ID."""
    source = await find_custom_reward(title)
    if not source:
        return False, f"No reward found matching '{title}'."

    cloned_title = f"{source['title']}{suffix}"[:45]
    payload = {
        "title": cloned_title,
        "cost": source["cost"],
        "prompt": source.get("prompt") or "",
        "is_enabled": bool(source.get("is_enabled", True)),
        "background_color": source.get("background_color") or "#9147FF",
        "is_user_input_required": bool(source.get("is_user_input_required", False)),
        "should_redemptions_skip_request_queue": bool(
            source.get("should_redemptions_skip_request_queue", False)
        ),
    }

    global_cd = source.get("global_cooldown_setting") or {}
    if global_cd.get("is_enabled"):
        payload["is_global_cooldown_enabled"] = True
        payload["global_cooldown_seconds"] = global_cd.get("global_cooldown_seconds", 0)

    max_stream = source.get("max_per_stream_setting") or {}
    if max_stream.get("is_enabled"):
        payload["is_max_per_stream_enabled"] = True
        payload["max_per_stream"] = max_stream.get("max_per_stream", 0)

    max_user = source.get("max_per_user_per_stream_setting") or {}
    if max_user.get("is_enabled"):
        payload["is_max_per_user_per_stream_enabled"] = True
        payload["max_per_user_per_stream"] = max_user.get("max_per_user_per_stream", 0)

    return await create_custom_reward(payload)


async def update_custom_reward(
    reward_id: str, reward_title: str, updates: dict
) -> tuple[bool, str]:
    """Updates an existing bot-owned custom reward via PATCH."""
    target_id, base_headers = _reward_headers()
    token = await get_valid_broadcaster_token()
    if not target_id or not token:
        return False, "Missing broadcaster ID or token."

    headers = {**base_headers, "Authorization": f"Bearer {token}"}
    url = "https://api.twitch.tv/helix/channel_points/custom_rewards"
    params = {"broadcaster_id": target_id, "id": reward_id}

    async with aiohttp.ClientSession() as session:
        async with session.patch(
            url, headers=headers, params=params, json=updates
        ) as resp:
            body = await resp.text()
            if resp.status == 200:
                updated = json.loads(body).get("data", [{}])[0]
                return True, f"Updated '{updated.get('title', reward_title)}'."
            if resp.status == 403:
                return (
                    False,
                    f"Cannot edit '{reward_title}'—it wasn't created by this bot's Client ID (clone it first).",
                )
            return False, f"Twitch rejected edit ({resp.status}): {body}"


async def delete_custom_reward(reward_id: str, reward_title: str) -> tuple[bool, str]:
    """Deletes a bot-owned custom reward via DELETE."""
    target_id, base_headers = _reward_headers()
    token = await get_valid_broadcaster_token()
    if not target_id or not token:
        return False, "Missing broadcaster ID or token."

    headers = {**base_headers, "Authorization": f"Bearer {token}"}
    url = "https://api.twitch.tv/helix/channel_points/custom_rewards"
    params = {"broadcaster_id": target_id, "id": reward_id}

    async with aiohttp.ClientSession() as session:
        async with session.delete(url, headers=headers, params=params) as resp:
            if resp.status == 204:
                return True, f"Deleted reward '{reward_title}'."
            body = await resp.text()
            if resp.status == 403:
                return (
                    False,
                    f"Cannot delete '{reward_title}'—it wasn't created by this bot's Client ID.",
                )
            return False, f"Twitch rejected delete ({resp.status}): {body}"


async def pause_startup_reward():
    """Pauses the configured bot-owned reward when a new stream starts."""
    if not config.STARTUP_PAUSE_REWARD:
        return

    reward = await find_custom_reward(config.STARTUP_PAUSE_REWARD)
    if not reward:
        print(
            f"[REWARDS WARNING] Startup reward '{config.STARTUP_PAUSE_REWARD}' not found."
        )
        return

    ok, msg = await update_custom_reward(
        reward["id"], reward["title"], {"is_paused": True}
    )
    prefix = "[REWARDS SUCCESS]" if ok else "[REWARDS ERROR]"
    print(f"{prefix} {msg}")


async def list_manageable_rewards() -> list[dict] | None:
    """Fetches all custom rewards owned by BROADCASTER_CLIENT_ID."""
    target_id, base_headers = _reward_headers()
    token = await get_valid_broadcaster_token()
    if not target_id or not token:
        return None

    headers = {**base_headers, "Authorization": f"Bearer {token}"}
    url = "https://api.twitch.tv/helix/channel_points/custom_rewards"
    params = {"broadcaster_id": target_id, "only_manageable_rewards": "true"}

    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, params=params) as resp:
            if resp.status != 200:
                body = await resp.text()
                print(f"[REWARD LIST ERROR] ({resp.status}): {body}")
                return None
            return (await resp.json()).get("data", [])


async def reset_reward_stream_limit(
    reward_id: str, reward_title: str, max_per_stream: int
) -> tuple[bool, str]:
    """Toggles max_per_stream off and back on to reset Twitch's current-stream redemption counter."""
    ok, msg = await update_custom_reward(
        reward_id, reward_title, {"is_max_per_stream_enabled": False}
    )
    if not ok:
        return False, msg

    ok, msg = await update_custom_reward(
        reward_id,
        reward_title,
        {
            "is_max_per_stream_enabled": True,
            "max_per_stream": max(1, int(max_per_stream)),
        },
    )
    if not ok:
        return (
            False,
            f"Disabled stream limit on '{reward_title}', but failed to re-enable: {msg}",
        )

    return (
        True,
        f"Reset per-stream redemption count for '{reward_title}' (limit: {max_per_stream}).",
    )


def parse_reward_kv_args(tokens: list[str]) -> dict:
    """Parses key=value options covering all Twitch Helix custom reward parameters."""
    updates: dict = {}
    true_vals = {"true", "1", "yes", "on"}
    false_vals = {"false", "0", "no", "off", "none"}
    bool_map = {**{k: True for k in true_vals}, **{k: False for k in false_vals}}

    for tok in tokens:
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        v_low = v.lower()

        if k == "title":
            if not v:
                raise ValueError("Title cannot be empty.")
            updates["title"] = v[:45]

        elif k == "cost":
            updates["cost"] = max(1, int(v))

        elif k == "prompt":
            updates["prompt"] = v[:200]

        elif k in ("input", "user_input", "is_user_input_required"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_user_input_required"] = bool_map[v_low]

        elif k in ("skipqueue", "skip_queue", "should_redemptions_skip_request_queue"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["should_redemptions_skip_request_queue"] = bool_map[v_low]

        elif k in ("enabled", "is_enabled"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_enabled"] = bool_map[v_low]

        elif k in ("paused", "is_paused"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_paused"] = bool_map[v_low]

        elif k in ("color", "background_color"):
            hex_val = v if v.startswith("#") else f"#{v}"
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", hex_val):
                raise ValueError("Color must be a 6-digit hex code (e.g. #9147FF).")
            updates["background_color"] = hex_val.upper()

        elif k in ("cooldown", "global_cooldown", "global_cooldown_seconds"):
            if v_low in false_vals:
                updates["is_global_cooldown_enabled"] = False
            else:
                secs = int(v)
                if secs <= 0:
                    updates["is_global_cooldown_enabled"] = False
                else:
                    updates["is_global_cooldown_enabled"] = True
                    updates["global_cooldown_seconds"] = secs

        elif k in ("cooldown_enabled", "is_global_cooldown_enabled"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_global_cooldown_enabled"] = bool_map[v_low]

        elif k in ("max_stream", "max_per_stream", "stream_limit"):
            if v_low in false_vals:
                updates["is_max_per_stream_enabled"] = False
            else:
                limit = int(v)
                if limit <= 0:
                    updates["is_max_per_stream_enabled"] = False
                else:
                    updates["is_max_per_stream_enabled"] = True
                    updates["max_per_stream"] = limit

        elif k in ("max_stream_enabled", "is_max_per_stream_enabled"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_max_per_stream_enabled"] = bool_map[v_low]

        elif k in ("max_user", "max_per_user", "max_per_user_per_stream", "user_limit"):
            if v_low in false_vals:
                updates["is_max_per_user_per_stream_enabled"] = False
            else:
                limit = int(v)
                if limit <= 0:
                    updates["is_max_per_user_per_stream_enabled"] = False
                else:
                    updates["is_max_per_user_per_stream_enabled"] = True
                    updates["max_per_user_per_stream"] = limit

        elif k in ("max_user_enabled", "is_max_per_user_per_stream_enabled"):
            if v_low not in bool_map:
                raise ValueError(f"Invalid boolean for {k}: {v}")
            updates["is_max_per_user_per_stream_enabled"] = bool_map[v_low]

    return updates
