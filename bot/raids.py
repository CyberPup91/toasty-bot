import asyncio
import re
import time
from datetime import UTC, datetime

import aiohttp

from bot import config, db
from bot.auth import get_valid_token
from bot.twitch_api import (
    get_channel_chat_modes,
    get_current_stream,
    get_stream_info,
    send_chat_as_bot,
)

RERUN_TAG_TOKENS = {
    "rerun",
    "reruns",
    "replay",
    "replays",
    "prerecorded",
    "vodcast",
    "vodcasts",
    "rebroadcast",
    "rebroadcasts",
    "restream",
    "restreams",
    "encore",
}

RERUN_TITLE_RE = re.compile(
    r"\b(?:reruns?|replays?|pre[-\s]?recorded|vodcasts?|re[-\s]?broadcasts?|re[-\s]?streams?|encore)\b",
    re.IGNORECASE,
)


def get_formatted_raiders() -> str | None:
    stream_id = db.get_current_stream_id()
    if not stream_id:
        return None

    rows = db.get_stream_raids(stream_id)
    if not rows:
        return None

    formatted = [
        f"{raider} ({viewers} viewers) - https://twitch.tv/{raider.lower()}"
        for raider, viewers in rows
    ]
    return " | ".join(formatted)


async def send_raiders_message(
    writer=None, notify_if_empty: bool = True, reply_fn=None
):
    raiders_list = get_formatted_raiders()
    if not raiders_list:
        if notify_if_empty:
            await send_chat_as_bot(
                "No raids recorded this stream yet!", writer=writer, reply_fn=reply_fn
            )
        return

    full_msg = (
        f"Huge thanks to tonight's raiders! Check out their channels: {raiders_list}"
    )
    if reply_fn is not None and len(full_msg) > 490:
        for idx in range(0, len(full_msg), 490):
            if idx > 0:
                await asyncio.sleep(0.4)
            await reply_fn(full_msg[idx : idx + 490])
        return

    await send_chat_as_bot(full_msg, writer=writer, reply_fn=reply_fn)


async def send_discord_raiders_webhook():
    if not config.DISCORD_WEBHOOK_URL:
        print("[DISCORD] DISCORD_WEBHOOK_URL not set in .env, skipping.")
        return

    stream_id = db.get_current_stream_id()
    if not stream_id:
        return

    rows = db.get_stream_raids(stream_id)
    if not rows:
        print("[DISCORD] No raiders recorded tonight, skipping webhook.")
        return

    raider_lines = [f"<https://twitch.tv/{raider.lower()}>" for raider, _ in rows]
    content = "**Tonight's Raiders:**\n" + "\n".join(raider_lines)
    payload = {"content": content, "flags": 4}

    async with aiohttp.ClientSession() as session:
        async with session.post(config.DISCORD_WEBHOOK_URL, json=payload) as resp:
            if resp.status in [200, 204]:
                print("[DISCORD SUCCESS] Posted raiders to Discord!")
            else:
                body = await resp.text()
                print(f"[DISCORD ERROR] ({resp.status}): {body}")


async def log_raid_to_google_sheet(raider_name: str, viewers: int, notes: str = ""):
    if not config.GOOGLE_FORM_ID or not config.FORM_ENTRY_RAIDER_NAME:
        return

    url = f"https://docs.google.com/forms/d/e/{config.GOOGLE_FORM_ID}/formResponse"
    payload = {
        config.FORM_ENTRY_RAIDER_NAME: raider_name,
        config.FORM_ENTRY_VIEWERS: str(viewers),
        config.FORM_ENTRY_TWITCH_URL: f"https://twitch.tv/{raider_name.lower()}",
        config.FORM_ENTRY_NOTES: notes,
        "fvv": "1",
        "pageHistory": "0",
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": f"https://docs.google.com/forms/d/e/{config.GOOGLE_FORM_ID}/viewform",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=payload, headers=headers) as resp:
                body = await resp.text()
                if resp.status in (200, 302, 303) and (
                    "Your response has been recorded" in body or "freebird" in body
                ):
                    print(
                        f"[GOOGLE SHEET SUCCESS] Logged raid from @{raider_name} ({viewers} viewers)"
                    )
                else:
                    print(
                        f"[GOOGLE SHEET ERROR] Incoming raid log submission rejected (HTTP {resp.status})."
                    )
    except Exception as e:
        print(f"[GOOGLE SHEET EXCEPTION] {e}")


async def log_outgoing_raid_to_google_sheet(
    target_name: str, viewers: int, notes: str = ""
):
    if not config.GOOGLE_FORM_ID_OUT or not config.FORM_ENTRY_OUT_TARGET:
        return

    url = f"https://docs.google.com/forms/d/e/{config.GOOGLE_FORM_ID_OUT}/formResponse"
    payload = {
        config.FORM_ENTRY_OUT_TARGET: target_name,
        config.FORM_ENTRY_OUT_VIEWERS: str(viewers),
        config.FORM_ENTRY_OUT_URL: f"https://twitch.tv/{target_name.lower()}",
        config.FORM_ENTRY_OUT_NOTES: notes,
        "fvv": "1",
        "pageHistory": "0",
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": f"https://docs.google.com/forms/d/e/{config.GOOGLE_FORM_ID_OUT}/viewform",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=payload, headers=headers) as resp:
                body = await resp.text()
                if resp.status in (200, 302, 303) and (
                    "Your response has been recorded" in body or "freebird" in body
                ):
                    print(
                        f"[GOOGLE SHEET SUCCESS] Logged outgoing raid to @{target_name} ({viewers} viewers)"
                    )
                else:
                    print(
                        f"[GOOGLE SHEET ERROR] Outgoing raid log submission rejected (HTTP {resp.status})."
                    )
    except Exception as e:
        print(f"[GOOGLE SHEET EXCEPTION] Outgoing raid log error: {e}")


def detect_rerun_reasons(stream: dict) -> list[str]:
    """Checks stream type, tags, and title for rerun/replay/pre-recorded indicators."""
    reasons: list[str] = []

    stream_type = (stream.get("type") or "live").lower()
    if stream_type != "live":
        reasons.append(f"type: {stream_type}")

    for tag in stream.get("tags") or []:
        normalized = re.sub(r"[\s_-]+", "", str(tag).lower())
        if normalized in RERUN_TAG_TOKENS:
            reasons.append(f"tag: {tag}")

    title = stream.get("title") or ""
    title_match = RERUN_TITLE_RE.search(title)
    if title_match:
        reasons.append(f"title: '{title_match.group(0)}'")

    return reasons


def format_stream_uptime(started_at: str | None) -> str:
    """Formats a Helix stream started_at ISO timestamp as uptime (e.g. '2h 15m' or '42m')."""
    if not started_at:
        return "unknown uptime"
    try:
        start_dt = datetime.fromisoformat(started_at)
        total_mins = max(0, int((datetime.now(UTC) - start_dt).total_seconds() // 60))
        hours, mins = divmod(total_mins, 60)
        if hours > 0:
            return f"{hours}h {mins}m"
        return f"{mins}m"
    except Exception:
        return "unknown uptime"


def format_relative_ago(ts: int | None) -> str:
    """Formats a Unix timestamp as a relative age string (e.g. '21d ago' or 'never')."""
    if ts is None:
        return "never"

    elapsed = max(0, int(time.time()) - int(ts))
    if elapsed < 3600:
        return "under 1h ago"
    if elapsed < 86400:
        return f"{elapsed // 3600}h ago"
    if elapsed < 60 * 86400:
        return f"{elapsed // 86400}d ago"
    return f"{elapsed // (30 * 86400)}mo ago"


def format_last_raided_out(login: str) -> str:
    """Returns a relative timestamp for the last outgoing raid (e.g. '21d ago' or 'never')."""
    record = db.get_last_raid_out(login)
    return format_relative_ago(record[0] if record else None)


async def get_live_raiders_summary(extra_logins: list[str] | None = None) -> list[str]:
    """
    Checks ALL historical raiders (plus any extra usernames) against GET /helix/streams
    and GET /helix/chat/settings.
    """
    raiders = db.get_all_unique_raiders()

    for name in extra_logins or []:
        clean = name.strip().lstrip("@").lower()
        if clean and clean not in raiders:
            raiders.append(clean)

    if not raiders:
        return ["No raiders recorded in the database yet."]

    token = await get_valid_token()
    clean_token = token.replace("oauth:", "").strip()
    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {clean_token}",
    }

    live_data: list[dict] = []
    chat_modes_list: list[list[str]] = []
    async with aiohttp.ClientSession() as session:
        for i in range(0, len(raiders), 100):
            batch = raiders[i : i + 100]
            params = [("user_login", r) for r in batch]
            async with session.get(
                "https://api.twitch.tv/helix/streams", headers=headers, params=params
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    print(f"[LIVE RAIDERS ERROR] ({resp.status}): {body}")
                    return [f"Failed to check live status (HTTP {resp.status})."]
                live_data.extend((await resp.json()).get("data", []))

        if not live_data:
            return [f"Checked {len(raiders)} past raider(s) — none are currently live."]

        chat_modes_list = await asyncio.gather(
            *(get_channel_chat_modes(s.get("user_id", ""), session) for s in live_data)
        )

    last_raided_map = db.get_all_last_raids_out()

    enriched = []
    for s, modes in zip(live_data, chat_modes_list):
        login = s["user_login"].lower()
        reasons = detect_rerun_reasons(s)
        last_ts = last_raided_map.get(login)
        enriched.append((bool(reasons), last_ts, s, modes))

    enriched.sort(
        key=lambda item: (
            item[0],
            0 if item[1] is None else 1,
            0 if item[1] is None else item[1],
            -int(item[2].get("viewer_count", 0)),
        )
    )

    header = f"Live raiders ({len(enriched)}/{len(raiders)}): "
    entries: list[str] = []
    for is_rerun, last_ts, s, modes in enriched:
        rerun_badge = " [RERUN]" if is_rerun else ""
        game = s.get("game_name") or "No Category"
        uptime = format_stream_uptime(s.get("started_at"))
        ago = format_relative_ago(last_ts)
        raided_label = f"raided {ago}" if ago != "never" else "never raided"
        mode_suffix = f", {', '.join(modes)}" if modes else ""
        entries.append(
            f"{s['user_name']}{rerun_badge} ({game}, {s['viewer_count']} viewers, up {uptime}, {raided_label}{mode_suffix}) twitch.tv/{s['user_login']}"
        )

    messages: list[str] = []
    current = header
    for entry in entries:
        sep = "" if current == header else " | "
        if len(current) + len(sep) + len(entry) <= 490:
            current += sep + entry
        else:
            if current.strip():
                messages.append(current)
            current = entry[:490]

    if current.strip():
        messages.append(current)

    return messages


async def check_raid_target_status(raw_target: str) -> str:
    """Checks if a target channel is live, flags reruns, compares category, and shows uptime, chat modes, and last raid out."""
    target_login = raw_target.strip().lstrip("@").lower()
    if not target_login:
        return "Usage: check <username>"

    last_raided = format_last_raided_out(target_login)

    target_stream = await get_current_stream(target_login)
    if not target_stream:
        user_id, last_game, _ = await get_stream_info(target_login)
        if not user_id:
            return f"Channel '{target_login}' was not found on Twitch."
        return (
            f"{target_login} is currently OFFLINE (last category: {last_game}) — "
            f"Last raided: {last_raided}."
        )

    target_name = target_stream.get("user_name") or target_login
    target_game = (target_stream.get("game_name") or "No Category").strip()
    viewers = target_stream.get("viewer_count", 0)
    uptime = format_stream_uptime(target_stream.get("started_at"))

    modes = await get_channel_chat_modes(target_stream.get("user_id", ""))
    chat_str = ", ".join(modes) if modes else "open"

    rerun_reasons = detect_rerun_reasons(target_stream)
    rerun_note = (
        f" [WARNING: RERUN DETECTED ({', '.join(rerun_reasons)})]"
        if rerun_reasons
        else ""
    )

    host_stream = await get_current_stream(config.TARGET_CHANNEL)
    if host_stream:
        host_game = (host_stream.get("game_name") or "No Category").strip()
        if target_game.lower() == host_game.lower():
            cat_status = f"SAME category ({target_game})"
        else:
            cat_status = (
                f"DIFFERENT category (theirs: {target_game} | ours: {host_game})"
            )
    else:
        cat_status = f"Category: {target_game}"

    return (
        f"{target_name} is LIVE ({viewers} viewers, up {uptime}){rerun_note} — "
        f"{cat_status} — Chat: {chat_str} — Last raided: {last_raided} — twitch.tv/{target_login}"
    )
