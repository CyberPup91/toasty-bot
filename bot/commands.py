import asyncio
import shlex
import time

from bot import config, db
from bot.raids import send_discord_raiders_webhook, send_raiders_message
from bot.redeems import (
    format_duration_compact,
    redeem_config,
)
from bot.rewards import (
    clone_custom_reward,
    create_custom_reward,
    delete_custom_reward,
    find_custom_reward,
    list_manageable_rewards,
    parse_reward_kv_args,
    reset_reward_stream_limit,
    update_custom_reward,
)
from bot.twitch_api import (
    get_stream_info,
    send_announcement,
    send_chat_as_bot,
    send_native_shoutout,
)

TIMER_USAGE_COOLDOWN = 4
_last_timer_usage_sent = 0.0


def parse_tags(tag_str: str) -> dict:
    tags = {}
    if tag_str.startswith("@"):
        for part in tag_str[1:].split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                tags[k] = v
    return tags


async def handle_command_logic(
    writer, sender: str, message_text: str, tags: dict, reply_fn=None
):
    global _last_timer_usage_sent

    content = message_text.strip()
    if not content.startswith(("$", "!")):
        return

    parts = content.split(" ")
    raw_cmd = parts[0].lower()
    args = parts[1:]

    # Keep "!" for !-prefixed custom commands; strip "$" for built-in & legacy $-commands
    cmd_trigger = raw_cmd if raw_cmd.startswith("!") else raw_cmd[1:]

    # Allow $redeem as an alias for $reward
    if cmd_trigger == "redeem":
        cmd_trigger = "reward"
        content = "$reward" + content[len("$redeem") :]

    # --------------------------------------------------------
    # $reloadredeems (Hot-reload redeems.yaml)
    # --------------------------------------------------------
    if cmd_trigger == "reloadredeems":
        if not config.is_allowed_to_manage_redeems(sender):
            return

        try:
            reward_count, trigger_count = redeem_config.reload()
            await send_chat_as_bot(
                f"Reloaded configuration ({reward_count} rewards, {trigger_count} triggers).",
                writer=writer,
                reply_fn=reply_fn,
            )
        except Exception as e:
            await send_chat_as_bot(
                f"Failed to reload configuration: {e}",
                writer=writer,
                reply_fn=reply_fn,
            )

    # --------------------------------------------------------
    # $reward / $redeem <list|info|create|clone|edit|reset|delete|confirm|cancel>
    # --------------------------------------------------------
    elif cmd_trigger == "reward":
        if not config.is_allowed_to_manage_redeems(sender):
            return

        sender_key = sender.lower().lstrip("@")
        raw_arg_str = content[len("$reward") :].strip()

        if not raw_arg_str:
            await send_chat_as_bot(
                'Usage: $reward <list|info|create|clone|edit|reset|delete|confirm|cancel> | Example: $reward edit "guide the raid!" paused=false max_stream=2',
                writer=writer,
                reply_fn=reply_fn,
            )
            return

        try:
            tokens = shlex.split(raw_arg_str)
        except ValueError as e:
            await send_chat_as_bot(
                f"Invalid quotes in command: {e}", writer=writer, reply_fn=reply_fn
            )
            return

        sub = tokens[0].lower()
        rest = tokens[1:]

        if sub == "list":
            owned = await list_manageable_rewards()
            if owned is None:
                await send_chat_as_bot(
                    "Failed to fetch bot-owned rewards from Twitch.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return
            if not owned:
                await send_chat_as_bot(
                    "No rewards are currently owned by this bot's Client ID.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            entries = []
            for r in owned:
                state = (
                    "paused"
                    if r.get("is_paused")
                    else ("enabled" if r.get("is_enabled") else "disabled")
                )
                entries.append(f"{r['title'].strip()} ({r['cost']} pts, {state})")
            await send_chat_as_bot(
                f"Bot-owned rewards: {' | '.join(entries)}"[:480],
                writer=writer,
                reply_fn=reply_fn,
            )
            return

        if sub == "info":
            if not rest:
                await send_chat_as_bot(
                    'Usage: $reward info "Reward Title"',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()
            r = await find_custom_reward(title)
            if not r:
                await send_chat_as_bot(
                    f"No reward found matching '{title}'.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            s_lim = r.get("max_per_stream_setting") or {}
            u_lim = r.get("max_per_user_per_stream_setting") or {}
            cd = r.get("global_cooldown_setting") or {}

            stream_str = (
                str(s_lim["max_per_stream"]) if s_lim.get("is_enabled") else "off"
            )
            user_str = (
                str(u_lim["max_per_user_per_stream"])
                if u_lim.get("is_enabled")
                else "off"
            )
            cd_str = (
                f"{cd['global_cooldown_seconds']}s" if cd.get("is_enabled") else "off"
            )

            summary = (
                f"'{r['title'].strip()}': cost={r['cost']}, enabled={r.get('is_enabled')}, "
                f"paused={r.get('is_paused')}, in_stock={r.get('is_in_stock')}, "
                f"input={r.get('is_user_input_required')}, skipqueue={r.get('should_redemptions_skip_request_queue')}, "
                f"max_stream={stream_str}, max_user={user_str}, cooldown={cd_str}, color={r.get('background_color')}"
            )
            await send_chat_as_bot(summary[:480], writer=writer, reply_fn=reply_fn)
            return

        if sub == "confirm":
            pending = config.PENDING_REWARD_ACTIONS.pop(sender_key, None)
            if not pending:
                await send_chat_as_bot(
                    "No pending reward action to confirm.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            if time.time() - pending["created_at"] > config.REWARD_CONFIRM_TTL:
                await send_chat_as_bot(
                    f"That reward confirmation expired ({config.REWARD_CONFIRM_TTL}s limit). Run the command again.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            action = pending["action"]
            if action == "create":
                _, msg = await create_custom_reward(pending["payload"])
            elif action == "clone":
                _, msg = await clone_custom_reward(
                    pending["title"], suffix=pending["suffix"]
                )
            elif action == "edit":
                _, msg = await update_custom_reward(
                    pending["reward_id"], pending["title"], pending["updates"]
                )
            elif action == "reset":
                _, msg = await reset_reward_stream_limit(
                    pending["reward_id"], pending["title"], pending["max_per_stream"]
                )
            elif action == "delete":
                _, msg = await delete_custom_reward(
                    pending["reward_id"], pending["title"]
                )
            else:
                msg = "Unknown staged action."

            await send_chat_as_bot(msg, writer=writer, reply_fn=reply_fn)
            return

        if sub == "cancel":
            if config.PENDING_REWARD_ACTIONS.pop(sender_key, None):
                await send_chat_as_bot(
                    "Cancelled pending reward change.", writer=writer, reply_fn=reply_fn
                )
            else:
                await send_chat_as_bot(
                    "No pending reward action to cancel.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
            return

        if sub == "create":
            if len(rest) < 2:
                await send_chat_as_bot(
                    'Usage: $reward create "Title" cost=500 [prompt="..."] [input=true] [skipqueue=false] [paused=false] [color=#9147FF] [cooldown=60] [max_stream=1] [max_user=1]',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()[:45]
            try:
                opts = parse_reward_kv_args(rest[1:])
            except ValueError as e:
                await send_chat_as_bot(
                    f"Invalid option: {e}", writer=writer, reply_fn=reply_fn
                )
                return

            if "cost" not in opts:
                await send_chat_as_bot(
                    "You must specify cost=<number> when creating a reward.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            payload = {"title": title, **opts}
            config.PENDING_REWARD_ACTIONS[sender_key] = {
                "action": "create",
                "payload": payload,
                "created_at": time.time(),
            }
            await send_chat_as_bot(
                f"Stage CREATE '{title}' (cost={payload['cost']})? Type '$reward confirm' within {config.REWARD_CONFIRM_TTL}s or '$reward cancel'.",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif sub == "clone":
            if not rest:
                await send_chat_as_bot(
                    'Usage: $reward clone "Existing Reward Title"',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()
            existing = await find_custom_reward(title)
            if not existing:
                await send_chat_as_bot(
                    f"No existing reward found matching '{title}'.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            cloned_name = f"{existing['title']} (Bot)"[:45]
            config.PENDING_REWARD_ACTIONS[sender_key] = {
                "action": "clone",
                "title": existing["title"],
                "suffix": " (Bot)",
                "created_at": time.time(),
            }
            await send_chat_as_bot(
                f"Stage CLONE '{existing['title']}' -> '{cloned_name}' (cost={existing['cost']})? Type '$reward confirm' within {config.REWARD_CONFIRM_TTL}s or '$reward cancel'.",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif sub == "edit":
            if len(rest) < 2:
                await send_chat_as_bot(
                    'Usage: $reward edit "Title" [title="New"] [cost=500] [prompt="..."] [enabled=true] [paused=false] [input=true] [skipqueue=false] [color=#9147FF] [cooldown=60] [max_stream=1] [max_user=1]',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()
            existing = await find_custom_reward(title)
            if not existing:
                await send_chat_as_bot(
                    f"No reward found matching '{title}'.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            try:
                updates = parse_reward_kv_args(rest[1:])
            except ValueError as e:
                await send_chat_as_bot(
                    f"Invalid option: {e}", writer=writer, reply_fn=reply_fn
                )
                return

            if not updates:
                await send_chat_as_bot(
                    "No valid fields provided (title=, cost=, prompt=, enabled=, paused=, input=, skipqueue=, color=, cooldown=, max_stream=, max_user=).",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            config.PENDING_REWARD_ACTIONS[sender_key] = {
                "action": "edit",
                "reward_id": existing["id"],
                "title": existing["title"],
                "updates": updates,
                "created_at": time.time(),
            }
            summary = ", ".join(f"{k}={v}" for k, v in updates.items())
            await send_chat_as_bot(
                f"Stage EDIT '{existing['title']}' ({summary})? Type '$reward confirm' within {config.REWARD_CONFIRM_TTL}s or '$reward cancel'.",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif sub == "reset":
            if not rest:
                await send_chat_as_bot(
                    'Usage: $reward reset "Reward Title"',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()
            existing = await find_custom_reward(title)
            if not existing:
                await send_chat_as_bot(
                    f"No reward found matching '{title}'.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            stream_setting = existing.get("max_per_stream_setting") or {}
            if not stream_setting.get("is_enabled"):
                await send_chat_as_bot(
                    f"'{existing['title'].strip()}' does not have a per-stream limit enabled.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            max_val = stream_setting.get("max_per_stream", 1)
            config.PENDING_REWARD_ACTIONS[sender_key] = {
                "action": "reset",
                "reward_id": existing["id"],
                "title": existing["title"],
                "max_per_stream": max_val,
                "created_at": time.time(),
            }
            await send_chat_as_bot(
                f"Stage RESET stream limit on '{existing['title'].strip()}' (re-opening {max_val} slot(s))? Type '$reward confirm' within {config.REWARD_CONFIRM_TTL}s or '$reward cancel'.",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif sub == "delete":
            if not rest:
                await send_chat_as_bot(
                    'Usage: $reward delete "Reward Title"',
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            title = rest[0].strip()
            existing = await find_custom_reward(title)
            if not existing:
                await send_chat_as_bot(
                    f"No reward found matching '{title}'.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            config.PENDING_REWARD_ACTIONS[sender_key] = {
                "action": "delete",
                "reward_id": existing["id"],
                "title": existing["title"],
                "created_at": time.time(),
            }
            await send_chat_as_bot(
                f"Stage DELETE '{existing['title']}' (cost={existing['cost']})? This cannot be undone! Type '$reward confirm' within {config.REWARD_CONFIRM_TTL}s or '$reward cancel'.",
                writer=writer,
                reply_fn=reply_fn,
            )

        else:
            await send_chat_as_bot(
                "Unknown subcommand. Use: $reward <list|info|create|clone|edit|reset|delete|confirm|cancel>",
                writer=writer,
                reply_fn=reply_fn,
            )

    # --------------------------------------------------------
    # $raiders / $raids
    # --------------------------------------------------------
    elif cmd_trigger in ["raiders", "raids"]:
        await send_raiders_message(writer, reply_fn=reply_fn)

    # --------------------------------------------------------
    # $time / $t / $timer / $tp
    # --------------------------------------------------------
    elif cmd_trigger in ["time", "t", "timer", "tp"]:
        if not config.is_privileged_user(sender, tags):
            return

        clean_args = [a for a in args if a]
        if not clean_args:
            now = time.time()
            if now - _last_timer_usage_sent >= TIMER_USAGE_COOLDOWN:
                _last_timer_usage_sent = now
                await send_chat_as_bot(
                    "Timer usage: $t <time> [label] | $tp <time> [label] | $tl <label> | $t pause/resume/stop/+2m",
                    writer=writer,
                    reply_fn=reply_fn,
                )

    # --------------------------------------------------------
    # $ending / $wrapup / $raidout
    # --------------------------------------------------------
    elif cmd_trigger in ["ending", "wrapup", "raidout"]:
        if not config.is_privileged_user(sender, tags):
            return

        await send_chat_as_bot("!raid", writer=writer)
        await asyncio.sleep(2)
        await send_chat_as_bot("!subraid", writer=writer)
        await asyncio.sleep(2)
        await send_chat_as_bot("!raid2", writer=writer)
        await asyncio.sleep(2)

        await send_raiders_message(writer, notify_if_empty=False)
        await send_discord_raiders_webhook()

    # --------------------------------------------------------
    # $so & $sso
    # --------------------------------------------------------
    elif cmd_trigger in ["so", "sso"]:
        if not config.is_privileged_user(sender, tags):
            return

        if not args:
            await send_chat_as_bot(f"Usage: ${cmd_trigger} <username>", writer=writer)
            return

        target_user = args[0].lower().lstrip("@")
        active_stream_id = db.get_current_stream_id()
        if active_stream_id:
            db.record_auto_shoutout(active_stream_id, target_user)

        target_id, game_name, bio = await get_stream_info(target_user)
        clean_bio = f" Bio: {bio[:135]}..." if bio else ""

        so_msg = (
            f"Check out {target_user}, last seen playing {game_name} 🍞 "
            f"Go follow: https://twitch.tv/{target_user} 🍞 {clean_bio}"
        )

        success = False
        if config.BROADCASTER_USER_ID and config.BOT_USER_ID:
            success = await send_announcement(
                config.BROADCASTER_USER_ID, config.BOT_USER_ID, so_msg, color="orange"
            )

        if not success:
            await send_chat_as_bot(f"/me ⭐ {so_msg}", writer=writer)

        if cmd_trigger == "sso" and target_id:
            await send_native_shoutout(target_id)

    # --------------------------------------------------------
    # $queue [pop|clear]
    # --------------------------------------------------------
    elif cmd_trigger in ("queue", "q"):
        sub = args[0].lower() if args else ""

        if sub in ("clear", "reset"):
            if not config.is_privileged_user(sender, tags):
                return
            removed = db.clear_redemption_queue()
            await send_chat_as_bot(
                f"Cleared {removed} item(s) from the redeem queue.",
                writer=writer,
                reply_fn=reply_fn,
            )
            return

        if sub in ("pop", "next", "skip"):
            if not config.is_privileged_user(sender, tags):
                return
            popped = db.pop_oldest_queued_redemption()
            if not popped:
                await send_chat_as_bot(
                    "Redeem queue is already empty.", writer=writer, reply_fn=reply_fn
                )
            else:
                _, popped_user, popped_label = popped
                await send_chat_as_bot(
                    f"Removed oldest queued redeem: {popped_user} — {popped_label}.",
                    writer=writer,
                    reply_fn=reply_fn,
                )
            return

        items = db.get_redemption_queue()
        if not items:
            await send_chat_as_bot(
                "Redeem queue is currently empty!", writer=writer, reply_fn=reply_fn
            )
            return

        total_seconds = sum(row[4] for row in items)
        total_str = (
            f", ~{format_duration_compact(total_seconds)} total"
            if total_seconds > 0
            else ""
        )

        preview_items = []
        for idx, (_, _, u_name, label, dur_sec) in enumerate(items[:5], start=1):
            dur_tag = f" ({format_duration_compact(dur_sec)})" if dur_sec > 0 else ""
            preview_items.append(f"{idx}. {u_name} — {label}{dur_tag}")

        extra = f" (+{len(items) - 5} more)" if len(items) > 5 else ""
        msg = f"Queue ({len(items)} total{total_str}): {' | '.join(preview_items)}{extra}"
        await send_chat_as_bot(msg[:480], writer=writer, reply_fn=reply_fn)

    # --------------------------------------------------------
    # $autoso
    # --------------------------------------------------------
    elif cmd_trigger == "autoso":
        if not config.is_privileged_user(sender, tags):
            return

        if not args:
            await send_chat_as_bot(
                "Usage: $autoso <add|del|list> [@username]",
                writer=writer,
                reply_fn=reply_fn,
            )
            return

        subaction = args[0].lower()

        if subaction == "list":
            friends = db.get_auto_so_friends()
            if not friends:
                await send_chat_as_bot(
                    "No friends configured for auto-shoutouts yet!",
                    writer=writer,
                    reply_fn=reply_fn,
                )
            else:
                await send_chat_as_bot(
                    f"Auto-shoutout friends: {', '.join(friends)}",
                    writer=writer,
                    reply_fn=reply_fn,
                )

        elif subaction in ["add", "append"]:
            if len(args) < 2:
                await send_chat_as_bot(
                    "Usage: $autoso add @username", writer=writer, reply_fn=reply_fn
                )
                return
            target = args[1].lower().lstrip("@")
            db.add_auto_so_friend(target, sender)
            await send_chat_as_bot(
                f"Added {target} to the auto-shoutout friends list!",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif subaction in ["del", "delete", "remove"]:
            if len(args) < 2:
                await send_chat_as_bot(
                    "Usage: $autoso del @username", writer=writer, reply_fn=reply_fn
                )
                return
            target = args[1].lower().lstrip("@")
            db.remove_auto_so_friend(target)
            await send_chat_as_bot(
                f"Removed {target} from the auto-shoutout friends list!",
                writer=writer,
                reply_fn=reply_fn,
            )

    # --------------------------------------------------------
    # $cmd
    # --------------------------------------------------------
    elif cmd_trigger == "cmd":
        if not config.is_privileged_user(sender, tags):
            return

        if not args:
            await send_chat_as_bot(
                "Usage: $cmd <add|edit|delete|list> <$cmdname|!cmdname> [response]",
                writer=writer,
                reply_fn=reply_fn,
            )
            return

        subaction = args[0].lower()

        if subaction == "list":
            cmds = db.list_custom_commands()
            if not cmds:
                await send_chat_as_bot(
                    "No custom commands set up yet!", writer=writer, reply_fn=reply_fn
                )
            else:
                await send_chat_as_bot(
                    f"Custom commands: {', '.join(cmds)}",
                    writer=writer,
                    reply_fn=reply_fn,
                )

        elif subaction in ["add", "edit"]:
            if len(args) < 3:
                await send_chat_as_bot(
                    "Usage: $cmd add <$cmdname|!cmdname> Response text here",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            raw_name = args[1].lower()
            if raw_name.startswith("!"):
                # Keep the "!" prefix in SQLite so it doesn't collide with "$" commands
                cmd_name = raw_name
                if cmd_name in {"!time", "!timer", "!tl"}:
                    await send_chat_as_bot(
                        f"Cannot override reserved timer command {cmd_name}.",
                        writer=writer,
                        reply_fn=reply_fn,
                    )
                    return
                display_name = cmd_name
            else:
                cmd_name = raw_name.lstrip("$")
                display_name = f"${cmd_name}"

            response_text = " ".join(args[2:])
            db.upsert_custom_command(cmd_name, response_text)
            await send_chat_as_bot(
                f"Command {display_name} updated successfully!",
                writer=writer,
                reply_fn=reply_fn,
            )

        elif subaction in ["delete", "del", "remove"]:
            if len(args) < 2:
                await send_chat_as_bot(
                    "Usage: $cmd delete <$cmdname|!cmdname>",
                    writer=writer,
                    reply_fn=reply_fn,
                )
                return

            raw_name = args[1].lower()
            if raw_name.startswith("!"):
                cmd_name = raw_name
                display_name = cmd_name
            else:
                cmd_name = raw_name.lstrip("$")
                display_name = f"${cmd_name}"

            db.delete_custom_command(cmd_name)
            await send_chat_as_bot(
                f"Command {display_name} deleted!",
                writer=writer,
                reply_fn=reply_fn,
            )

    # --------------------------------------------------------
    # DYNAMIC CUSTOM COMMAND
    # --------------------------------------------------------
    else:
        response = db.get_custom_command(cmd_trigger)
        if response:
            await send_chat_as_bot(response, writer=writer, reply_fn=reply_fn)
            
