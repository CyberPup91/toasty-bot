import asyncio

from bot import config, db
from bot.auth import init_global_twitch_ids, validate_or_refresh_token
from bot.commands import handle_command_logic, parse_tags
from bot.eventsub import (
    bot_whisper_eventsub_listener,
    eventsub_listener,
    stream_monitor_loop,
)
from bot.rewards import pause_startup_reward
from bot.twitch_api import (
    get_current_stream,
    get_stream_info,
    send_announcement,
    send_chat_as_bot,
)
from bot.web import start_web_server


async def run():
    token = await validate_or_refresh_token()
    if not token:
        print("[CRITICAL] Could not acquire a valid BOT_TOKEN.")
        return

    clean_token = token.replace("oauth:", "")
    await init_global_twitch_ids()

    current_stream = await get_current_stream(config.TARGET_CHANNEL)
    if current_stream:
        current_stream_id = current_stream["id"]
        if db.start_new_stream(current_stream_id):
            await pause_startup_reward()
        print(f"[STREAM] Currently live. Stream ID: {current_stream_id}")
    else:
        print("[STREAM] Channel is currently offline.")

    web_runner = await start_web_server()

    print(f"[IRC] Connecting to Twitch IRC for #{config.TARGET_CHANNEL}...")
    reader, writer = await asyncio.open_connection("irc.chat.twitch.tv", 6667)

    writer.write(b"CAP REQ :twitch.tv/tags twitch.tv/commands twitch.tv/membership\r\n")
    writer.write(f"PASS oauth:{clean_token}\r\n".encode())
    writer.write(f"NICK {config.BOT_NICK}\r\n".encode())
    writer.write(f"JOIN #{config.TARGET_CHANNEL}\r\n".encode())
    await writer.drain()

    eventsub_task = asyncio.create_task(
        eventsub_listener(writer, config.BROADCASTER_USER_ID)
    )
    whisper_task = asyncio.create_task(bot_whisper_eventsub_listener())
    monitor_task = asyncio.create_task(stream_monitor_loop())

    print("--------------------------------------------------")
    print(f"Bot ({config.BOT_NICK}) is LIVE on #{config.TARGET_CHANNEL}!")
    print("--------------------------------------------------")

    try:
        while True:
            data = await reader.readline()
            if not data:
                break

            line = data.decode("utf-8", errors="ignore").strip()

            if line.startswith("PING"):
                writer.write(b"PONG :tmi.twitch.tv\r\n")
                await writer.drain()
                continue

            if "PRIVMSG" in line:
                parts = line.split(" ", 4)
                tags = parse_tags(parts[0]) if line.startswith("@") else {}

                sender_login = ""
                if "!" in line:
                    sender_login = (
                        line.split("!", 1)[0].lstrip("@").split(":")[-1].lower()
                    )

                sender = tags.get("display-name") or sender_login or "Unknown"
                if not sender_login:
                    sender_login = sender.lower()

                message_text = line.split(f"PRIVMSG #{config.TARGET_CHANNEL} :", 1)[-1]

                # Shared Chat detection: ignore mirrored messages from other streamers' chats
                room_id = tags.get("room-id") or str(config.BROADCASTER_USER_ID or "")
                source_room_id = tags.get("source-room-id")
                is_local_chat = not source_room_id or source_room_id == room_id

                # Auto-Shoutout Friends Check (local chat only)
                active_stream_id = db.get_current_stream_id()
                if (
                    is_local_chat
                    and active_stream_id
                    and db.is_auto_so_friend(sender_login)
                ):
                    if not db.has_been_auto_shouted_out(active_stream_id, sender_login):
                        db.record_auto_shoutout(active_stream_id, sender_login)
                        print(
                            f"[AUTO-SO] Triggered automatic shoutout for friend: {sender} ({sender_login})"
                        )

                        _, game_name, bio = await get_stream_info(sender_login)
                        clean_bio = f" Bio: {bio[:160]}..." if bio else ""

                        so_msg = (
                            f"Check out {sender}, last seen playing {game_name} 🍞 "
                            f"Go follow: https://twitch.tv/{sender_login} 🍞 {clean_bio}"
                        )

                        success = False
                        if config.BROADCASTER_USER_ID and config.BOT_USER_ID:
                            success = await send_announcement(
                                config.BROADCASTER_USER_ID,
                                config.BOT_USER_ID,
                                so_msg,
                                color="orange",
                            )

                        if not success:
                            await send_chat_as_bot(f"/me ⭐ {so_msg}", writer=writer)

                await handle_command_logic(writer, sender_login, message_text, tags)

    finally:
        print("[BOT] Shutting down...")
        eventsub_task.cancel()
        whisper_task.cancel()
        monitor_task.cancel()

        try:
            await asyncio.gather(
                eventsub_task, whisper_task, monitor_task, return_exceptions=True
            )
        except Exception:
            pass

        if web_runner is not None:
            await web_runner.cleanup()

        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
