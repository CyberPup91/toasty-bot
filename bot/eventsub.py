import asyncio

import aiohttp

from bot import config, db
from bot.auth import validate_or_refresh_broadcaster_token, validate_or_refresh_token
from bot.commands import handle_command_logic
from bot.raids import (
    check_raid_target_status,
    get_live_raiders_summary,
    log_outgoing_raid_to_google_sheet,
    log_raid_to_google_sheet,
)
from bot.redeems import log_redeem, redeem_config
from bot.rewards import pause_startup_reward
from bot.twitch_api import (
    get_current_stream,
    get_stream_info,
    is_channel_moderator_or_higher,
    send_announcement,
    send_chat_as_bot,
    send_native_shoutout,
    send_whisper,
)


async def handle_raid_in(event: dict, stream_id: str):
    raider = event.get(
        "from_broadcaster_user_name",
        event.get("from_broadcaster_user_login", "Unknown"),
    )
    viewers = int(event.get("viewers", 0))
    raider_login = event.get("from_broadcaster_user_login", raider)

    print(f"[RAID IN] {raider} raided #{config.TARGET_CHANNEL} with {viewers} viewers!")
    db.record_raid(stream_id, raider_login, viewers)

    raider_id, game_name, bio = await get_stream_info(raider_login)
    clean_bio = f" Bio: {bio[:120]}..." if bio else ""

    so_msg = (
        f"Check out {raider_login}, last seen playing {game_name} 🍞 "
        f"Go follow: https://twitch.tv/{raider_login} 🍞 {clean_bio}"
    )

    await asyncio.sleep(15)

    success = False
    if config.BROADCASTER_USER_ID and config.BOT_USER_ID:
        success = await send_announcement(
            config.BROADCASTER_USER_ID, config.BOT_USER_ID, so_msg, color="orange"
        )

    if not success:
        await send_chat_as_bot(f"/me ⭐ {so_msg}")

    if raider_id:
        await send_native_shoutout(raider_id)

    await log_raid_to_google_sheet(raider_login, viewers)


async def handle_raid_out(writer, event: dict):
    target_name = event.get(
        "to_broadcaster_user_name",
        event.get("to_broadcaster_user_login", "Unknown"),
    )
    target_login = event.get("to_broadcaster_user_login", target_name)
    viewers = int(event.get("viewers", 0))
    print(
        f"[RAID OUT] #{config.TARGET_CHANNEL} raided {target_name} with {viewers} viewers!"
    )
    db.record_raid_out(db.get_current_stream_id(), target_login, viewers)
    await log_outgoing_raid_to_google_sheet(target_name, viewers)


async def handle_redemption_event(writer, event_topic: str, event: dict):
    """Processes Channel Point redemption .add and .update events via redeems.yaml."""
    redemption_id = event.get("id", "")
    status = (event.get("status") or "").lower()
    user_id = str(event.get("user_id") or "")
    user_name = event.get("user_name") or event.get("user_login") or ""
    user_input = event.get("user_input") or ""
    reward = event.get("reward") or {}
    reward_title = reward.get("title") or ""

    print(
        f"[REDEEM {event_topic.upper()}] '{reward_title}' by {user_name} ({user_id}) "
        f"(status={status}, input={user_input!r})"
    )

    cmd = await redeem_config.build_command(
        redemption_id=redemption_id,
        reward_title=reward_title,
        event_topic=event_topic,
        status=status,
        user_id=user_id,
        user_name=user_name,
        user_input=user_input,
        broadcaster_id=config.BROADCASTER_USER_ID,
    )

    if cmd:
        print(f"[REDEEM TRIGGER] Executing chat command: {cmd}")
        await send_chat_as_bot(cmd, writer=writer)

    # Track live queue state for rewards awaiting fulfillment
    if event_topic == "add" and status == "unfulfilled":
        if redeem_config.should_track_in_queue(reward_title):
            preview = await redeem_config.resolve_timer_preview(
                reward_title=reward_title,
                user_id=user_id,
                user_name=user_name,
                user_input=user_input,
                broadcaster_id=config.BROADCASTER_USER_ID,
            )
            if preview:
                _, _, label, duration_seconds = preview
            else:
                label = reward_title
                duration_seconds = 0

            db.enqueue_redemption(
                redemption_id=redemption_id,
                reward_title=reward_title,
                user_name=user_name,
                user_input=user_input,
                label=label,
                duration_seconds=duration_seconds,
            )

    elif event_topic == "update" and status in ("fulfilled", "canceled"):
        db.dequeue_redemption(redemption_id)

    # Log every redeem (matched or unmatched) for later timer-label auditing
    matched_rule, matched_pattern = redeem_config.match_reward_and_trigger(
        reward_title, user_input
    )
    log_label = None
    log_duration = None
    if matched_rule and event_topic == "add" and status == "unfulfilled":
        preview_for_log = await redeem_config.resolve_timer_preview(
            reward_title=reward_title,
            user_id=user_id,
            user_name=user_name,
            user_input=user_input,
            broadcaster_id=config.BROADCASTER_USER_ID,
        )
        if preview_for_log:
            _, _, log_label, log_duration = preview_for_log

    log_redeem(
        event_topic=event_topic,
        event=event,
        matched_rule=matched_rule,
        matched_pattern=matched_pattern,
        label=log_label,
        duration_seconds=log_duration,
        executed_cmd=cmd,
    )



async def stream_monitor_loop():
    print("[STREAM MONITOR] Started monitoring live status...")
    while True:
        try:
            current_stream = await get_current_stream(config.TARGET_CHANNEL)
            if current_stream:
                live_stream_id = current_stream["id"]
                if db.is_stream_currently_tracked(live_stream_id):
                    db.touch_stream_live(live_stream_id)
                elif db.start_new_stream(live_stream_id):
                    await pause_startup_reward()
        except Exception as e:
            print(f"[STREAM MONITOR ERROR] {type(e).__name__}: {e}")

        await asyncio.sleep(60)


async def eventsub_listener(writer, broadcaster_id: str):
    """Maintains the broadcaster Twitch EventSub WebSocket."""
    base_eventsub_url = "wss://eventsub.wss.twitch.tv/ws?keepalive_timeout_seconds=30"
    eventsub_url = base_eventsub_url
    reconnecting = False

    while True:
        try:
            bot_token = await validate_or_refresh_token()
            broadcaster_token = await validate_or_refresh_broadcaster_token()

            if not bot_token:
                print(
                    "[EVENTSUB ERROR] Unable to acquire valid BOT_TOKEN. Retrying in 10s..."
                )
                await asyncio.sleep(10)
                continue

            clean_bot_token = bot_token.replace("oauth:", "").strip()
            clean_broadcaster_token = (
                broadcaster_token.replace("oauth:", "").strip()
                if broadcaster_token
                else None
            )
            broadcaster_client_id = config.get_broadcaster_client_id()

            async with aiohttp.ClientSession() as session:
                print(
                    f"[EVENTSUB] Connecting to "
                    f"{'Twitch reconnect URL' if reconnecting else 'EventSub'}..."
                )

                async with session.ws_connect(eventsub_url, heartbeat=30) as ws:
                    welcome = await ws.receive_json()
                    metadata = welcome.get("metadata", {})

                    if metadata.get("message_type") != "session_welcome":
                        print("[EVENTSUB ERROR] Did not receive session_welcome.")
                        eventsub_url = base_eventsub_url
                        reconnecting = False
                        await asyncio.sleep(5)
                        continue

                    session_id = welcome["payload"]["session"]["id"]
                    print(f"[EVENTSUB] Connected. Session ID: {session_id}")

                    if reconnecting:
                        print(
                            "[EVENTSUB] Reconnected; existing subscriptions transferred."
                        )
                    else:
                        if clean_broadcaster_token:
                            eventsub_auth_token = clean_broadcaster_token
                            eventsub_client_id = broadcaster_client_id
                        else:
                            eventsub_auth_token = clean_bot_token
                            eventsub_client_id = config.CLIENT_ID

                        subscriptions = [
                            (
                                eventsub_auth_token,
                                eventsub_client_id,
                                {
                                    "type": "channel.raid",
                                    "version": "1",
                                    "condition": {
                                        "to_broadcaster_user_id": broadcaster_id
                                    },
                                },
                            ),
                            (
                                eventsub_auth_token,
                                eventsub_client_id,
                                {
                                    "type": "channel.raid",
                                    "version": "1",
                                    "condition": {
                                        "from_broadcaster_user_id": broadcaster_id
                                    },
                                },
                            ),
                        ]

                        if clean_broadcaster_token:
                            subscriptions.extend(
                                [
                                    (
                                        clean_broadcaster_token,
                                        broadcaster_client_id,
                                        {
                                            "type": "channel.channel_points_custom_reward_redemption.add",
                                            "version": "1",
                                            "condition": {
                                                "broadcaster_user_id": broadcaster_id
                                            },
                                        },
                                    ),
                                    (
                                        clean_broadcaster_token,
                                        broadcaster_client_id,
                                        {
                                            "type": "channel.channel_points_custom_reward_redemption.update",
                                            "version": "1",
                                            "condition": {
                                                "broadcaster_user_id": broadcaster_id
                                            },
                                        },
                                    ),
                                ]
                            )
                        else:
                            print(
                                "[EVENTSUB WARNING] No BROADCASTER_TOKEN available; "
                                "Channel Point redemption subscriptions skipped."
                            )

                        for auth_token, req_client_id, subscription in subscriptions:
                            headers = {
                                "Client-ID": req_client_id,
                                "Authorization": f"Bearer {auth_token}",
                                "Content-Type": "application/json",
                            }
                            payload = {
                                **subscription,
                                "transport": {
                                    "method": "websocket",
                                    "session_id": session_id,
                                },
                            }

                            async with session.post(
                                "https://api.twitch.tv/helix/eventsub/subscriptions",
                                headers=headers,
                                json=payload,
                            ) as resp:
                                if resp.status == 202:
                                    print(
                                        f"[EVENTSUB] Subscribed to {subscription['type']} "
                                        f"({subscription['condition']})"
                                    )
                                else:
                                    body = await resp.text()
                                    print(
                                        f"[EVENTSUB ERROR] Subscription failed "
                                        f"({resp.status}) for {subscription['type']}: {body}"
                                    )

                    reconnecting = False
                    eventsub_url = base_eventsub_url

                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                data = msg.json()
                            except Exception as e:
                                print(f"[EVENTSUB ERROR] Invalid JSON: {e}")
                                continue

                            metadata = data.get("metadata", {})
                            message_type = metadata.get("message_type")

                            if message_type == "session_keepalive":
                                continue

                            elif message_type == "session_reconnect":
                                reconnect_url = (
                                    data.get("payload", {})
                                    .get("session", {})
                                    .get("reconnect_url")
                                )
                                if reconnect_url:
                                    eventsub_url = reconnect_url
                                    reconnecting = True
                                else:
                                    eventsub_url = base_eventsub_url
                                    reconnecting = False
                                break

                            elif message_type == "notification":
                                payload = data.get("payload", {})
                                subscription = payload.get("subscription", {})
                                event = payload.get("event", {})
                                event_type = subscription.get("type")

                                if event_type == "channel.raid":
                                    if (
                                        event.get("to_broadcaster_user_id")
                                        == broadcaster_id
                                    ):
                                        current_stream_id = db.get_current_stream_id()
                                        if current_stream_id:
                                            await handle_raid_in(
                                                event, current_stream_id
                                            )
                                        else:
                                            print(
                                                "[RAID IN] Ignoring raid (channel offline)."
                                            )

                                    elif (
                                        event.get("from_broadcaster_user_id")
                                        == broadcaster_id
                                    ):
                                        await handle_raid_out(writer, event)

                                elif (
                                    event_type
                                    == "channel.channel_points_custom_reward_redemption.add"
                                ):
                                    await handle_redemption_event(writer, "add", event)

                                elif (
                                    event_type
                                    == "channel.channel_points_custom_reward_redemption.update"
                                ):
                                    await handle_redemption_event(
                                        writer, "update", event
                                    )

                            elif message_type == "revocation":
                                subscription = data.get("payload", {}).get(
                                    "subscription", {}
                                )
                                print(
                                    f"[EVENTSUB WARNING] Subscription revoked: "
                                    f"{subscription.get('type')} status={subscription.get('status')}"
                                )
                                eventsub_url = base_eventsub_url
                                reconnecting = False
                                break

                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            print(
                                f"[EVENTSUB] WebSocket closed. Code: {ws.close_code}, "
                                f"Exception: {ws.exception()}"
                            )
                            eventsub_url = base_eventsub_url
                            reconnecting = False
                            break

        except asyncio.CancelledError:
            print("[EVENTSUB] Listener stopped.")
            return

        except Exception as e:
            print(f"[EVENTSUB ERROR] {type(e).__name__}: {e}")
            eventsub_url = base_eventsub_url
            reconnecting = False

        print("[EVENTSUB] Reconnecting in 5 seconds...")
        await asyncio.sleep(5)


async def bot_whisper_eventsub_listener():
    """Maintains a dedicated EventSub WebSocket authenticated as BOT_USER_ID for whispers."""
    base_eventsub_url = "wss://eventsub.wss.twitch.tv/ws?keepalive_timeout_seconds=30"
    eventsub_url = base_eventsub_url
    reconnecting = False

    while True:
        try:
            bot_token = await validate_or_refresh_token()
            if not bot_token or not config.BOT_USER_ID:
                print(
                    "[WHISPER WS ERROR] Missing BOT_TOKEN or BOT_USER_ID. Retrying in 10s..."
                )
                await asyncio.sleep(10)
                continue

            clean_bot_token = bot_token.replace("oauth:", "").strip()

            async with aiohttp.ClientSession() as session:
                print(
                    f"[WHISPER WS] Connecting to "
                    f"{'Twitch reconnect URL' if reconnecting else 'EventSub'}..."
                )

                async with session.ws_connect(eventsub_url, heartbeat=30) as ws:
                    welcome = await ws.receive_json()
                    metadata = welcome.get("metadata", {})

                    if metadata.get("message_type") != "session_welcome":
                        print("[WHISPER WS ERROR] Did not receive session_welcome.")
                        eventsub_url = base_eventsub_url
                        reconnecting = False
                        await asyncio.sleep(5)
                        continue

                    session_id = welcome["payload"]["session"]["id"]
                    print(f"[WHISPER WS] Connected. Session ID: {session_id}")

                    if reconnecting:
                        print(
                            "[WHISPER WS] Reconnected; whisper subscription transferred."
                        )
                    else:
                        headers = {
                            "Client-ID": config.CLIENT_ID,
                            "Authorization": f"Bearer {clean_bot_token}",
                            "Content-Type": "application/json",
                        }
                        payload = {
                            "type": "user.whisper.message",
                            "version": "1",
                            "condition": {"user_id": str(config.BOT_USER_ID)},
                            "transport": {
                                "method": "websocket",
                                "session_id": session_id,
                            },
                        }

                        async with session.post(
                            "https://api.twitch.tv/helix/eventsub/subscriptions",
                            headers=headers,
                            json=payload,
                        ) as resp:
                            if resp.status == 202:
                                print(
                                    f"[WHISPER WS] Subscribed to user.whisper.message "
                                    f"({{'user_id': '{config.BOT_USER_ID}'}})"
                                )
                            else:
                                body = await resp.text()
                                print(
                                    f"[WHISPER WS ERROR] Subscription failed "
                                    f"({resp.status}): {body}"
                                )

                    reconnecting = False
                    eventsub_url = base_eventsub_url

                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                data = msg.json()
                            except Exception as e:
                                print(f"[WHISPER WS ERROR] Invalid JSON: {e}")
                                continue

                            metadata = data.get("metadata", {})
                            message_type = metadata.get("message_type")

                            if message_type == "session_keepalive":
                                continue

                            elif message_type == "session_reconnect":
                                reconnect_url = (
                                    data.get("payload", {})
                                    .get("session", {})
                                    .get("reconnect_url")
                                )
                                if reconnect_url:
                                    eventsub_url = reconnect_url
                                    reconnecting = True
                                else:
                                    eventsub_url = base_eventsub_url
                                    reconnecting = False
                                break

                            elif message_type == "notification":
                                payload = data.get("payload", {})
                                event_type = payload.get("subscription", {}).get("type")
                                event = payload.get("event", {})

                                if event_type == "user.whisper.message":
                                    from_id = str(event.get("from_user_id") or "")
                                    from_login = (
                                        event.get("from_user_login") or ""
                                    ).lower()
                                    text = (
                                        (event.get("whisper") or {}).get("text") or ""
                                    ).strip()

                                    if from_id != str(
                                        config.BOT_USER_ID
                                    ) and await is_channel_moderator_or_higher(
                                        from_id, from_login
                                    ):
                                        parts = text.split()
                                        cmd = parts[0].lower() if parts else ""

                                        if cmd in (
                                            "$raiders",
                                            "$raidtargets",
                                            "raiders",
                                            "raidtargets",
                                        ):
                                            replies = await get_live_raiders_summary(
                                                parts[1:]
                                            )
                                            for idx, msg_chunk in enumerate(replies):
                                                if idx > 0:
                                                    await asyncio.sleep(0.4)
                                                await send_whisper(from_id, msg_chunk)

                                        elif cmd in (
                                            "$check",
                                            "check",
                                            "$raidcheck",
                                            "raidcheck",
                                        ):
                                            target = parts[1] if len(parts) > 1 else ""
                                            reply = await check_raid_target_status(
                                                target
                                            )
                                            await send_whisper(from_id, reply)

                                        elif cmd in (
                                            "$help",
                                            "help",
                                            "$commands",
                                            "commands",
                                        ):
                                            redeem_help = (
                                                " | $reward / $redeem <list|info|create|clone|edit|reset|delete|confirm|cancel> | $reloadredeems"
                                                if config.is_allowed_to_manage_redeems(
                                                    from_login
                                                )
                                                else ""
                                            )
                                            help_msg = (
                                                "Whisper commands: "
                                                "raidtargets [extra_users] | "
                                                "check <user> | "
                                                "$cmd <add|edit|delete|list> | "
                                                "$autoso <add|del|list>"
                                                f"{redeem_help}"
                                            )
                                            await send_whisper(from_id, help_msg)

                                        elif text.startswith("$"):
                                            allowed_whisper_cmds = {
                                                "cmd",
                                                "autoso",
                                                "raiders",
                                                "raids",
                                                "check",
                                                "raidcheck",
                                                "queue",
                                                "q",
                                            }
                                            if config.is_allowed_to_manage_redeems(
                                                from_login
                                            ):
                                                allowed_whisper_cmds.update(
                                                    {
                                                        "reward",
                                                        "redeem",
                                                        "reloadredeems",
                                                    }
                                                )

                                            bare = cmd.lstrip("$")
                                            if bare in allowed_whisper_cmds:

                                                async def _whisper_reply(msg: str):
                                                    await send_whisper(from_id, msg)

                                                await handle_command_logic(
                                                    writer=None,
                                                    sender=from_login,
                                                    message_text=text,
                                                    tags={"mod": "1"},
                                                    reply_fn=_whisper_reply,
                                                )

                            elif message_type == "revocation":
                                sub = data.get("payload", {}).get("subscription", {})
                                print(
                                    f"[WHISPER WS WARNING] Subscription revoked: "
                                    f"{sub.get('type')} status={sub.get('status')}"
                                )
                                eventsub_url = base_eventsub_url
                                reconnecting = False
                                break

                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            print(
                                f"[WHISPER WS] WebSocket closed. Code: {ws.close_code}, "
                                f"Exception: {ws.exception()}"
                            )
                            eventsub_url = base_eventsub_url
                            reconnecting = False
                            break

        except asyncio.CancelledError:
            print("[WHISPER WS] Listener stopped.")
            return

        except Exception as e:
            print(f"[WHISPER WS ERROR] {type(e).__name__}: {e}")
            eventsub_url = base_eventsub_url
            reconnecting = False

        print("[WHISPER WS] Reconnecting in 5 seconds...")
        await asyncio.sleep(5)
