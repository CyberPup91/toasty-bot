from datetime import datetime, timezone
import json
import re
import time
from collections import deque
from pathlib import Path

import aiohttp
import yaml

from bot import config
from bot.twitch_api import get_subscriber_status

_sub_status_cache: dict[str, tuple[bool, str | None, float]] = {}

def log_redeem(
    event_topic: str,
    event: dict,
    *,
    matched_rule: str | None = None,
    matched_pattern: str | None = None,
    label: str | None = None,
    duration_seconds: int | None = None,
    executed_cmd: str | None = None,
    path: str = config.REDEEMS_LOG_PATH,
) -> None:
  """Appends every redeem event to a JSONL file for pattern & mismatch auditing."""
  log_path = Path(path)
  log_path.parent.mkdir(parents=True, exist_ok=True)
  reward = event.get("reward") or {}
  entry = {
      "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
      "topic": event_topic,
      "redemption_id": event.get("id", ""),
      "status": (event.get("status") or "").lower(),
      "user_name": event.get("user_name") or event.get("user_login") or "",
      "user_id": str(event.get("user_id") or ""),
      "reward_id": reward.get("id", ""),
      "reward_title": reward.get("title") or "",
      "cost": reward.get("cost"),
      "user_input": event.get("user_input") or "",
      "matched_rule": matched_rule,
      "matched_pattern": matched_pattern,
      "label": label,
      "duration_seconds": duration_seconds,
      "executed_cmd": executed_cmd,
  }
  try:
    with log_path.open("a", encoding="utf-8") as f:
      f.write(json.dumps(entry, ensure_ascii=False) + "\n")
  except Exception as e:
    print(f"[REDEEM LOG ERROR] Failed to write {log_path}: {e}")

def parse_duration_seconds(raw_duration: str | float | None) -> int:
    """Converts duration strings like '5', '5m', '30s', '1m30s' into total seconds."""
    if raw_duration is None:
        return 0
    s = str(raw_duration).strip().lower()
    if not s:
        return 0
    if s.isdigit():
        return int(s) * 60

    total = 0
    matched = False
    for num, unit in re.findall(r"(\d+)\s*([hms])", s):
        matched = True
        val = int(num)
        if unit == "h":
            total += val * 3600
        elif unit == "m":
            total += val * 60
        elif unit == "s":
            total += val
    if matched:
        return total

    try:
        return int(float(s) * 60)
    except ValueError:
        return 0


def format_duration_compact(total_seconds: int) -> str:
    """Formats seconds into compact display like '5m', '1m 30s', or '1h 15m'."""
    if total_seconds <= 0:
        return "0m"
    hours, rem = divmod(total_seconds, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs:
        parts.append(f"{secs}s")
    return " ".join(parts)


class RedeemConfig:
    def __init__(self, path: str = config.REDEEMS_CONFIG_PATH):
        self.path = Path(path)
        self.triggers: list[tuple[re.Pattern, str]] = []
        self.rewards: dict[str, dict] = {}
        self.processed_ids: deque[str] = deque(maxlen=500)
        self.reload()

    async def resolve_timer_preview(
        self,
        reward_title: str,
        user_id: str = "",
        user_name: str = "",
        user_input: str = "",
        broadcaster_id: str | None = None,
    ) -> tuple[str, str, str, int] | None:
        """
        Resolves (prefix, duration_raw, label, duration_seconds) for a timer reward
        without marking the redemption as processed. Returns None if not a timer reward.
        """
        reward = self.rewards.get(reward_title.strip().lower())
        if not reward:
            return None

        action_type = reward.get("type", "timer").strip().lower()
        if action_type != "timer":
            return None

        needs_sub_check = any(
            key in reward
            for key in (
                "sub_duration_minutes",
                "non_sub_duration_minutes",
                "tier_durations",
                "sub_command_prefix",
                "non_sub_command_prefix",
            )
        )

        is_sub = False
        tier = None
        if needs_sub_check and broadcaster_id and user_id:
            cache_key = f"{broadcaster_id}:{user_id}"
            cached = _sub_status_cache.get(cache_key)
            if cached and time.time() < cached[2]:
                is_sub, tier = cached[0], cached[1]
            else:
                async with aiohttp.ClientSession() as session:
                    is_sub, tier = await get_subscriber_status(
                        session=session,
                        client_id=config.get_broadcaster_client_id(),
                        broadcaster_id=str(broadcaster_id),
                        user_id=str(user_id),
                    )
                _sub_status_cache[cache_key] = (is_sub, tier, time.time() + 300)
                print(
                    f"[REDEEM SUB CHECK] user={user_name} ({user_id}) -> "
                    f"is_sub={is_sub}, tier={tier}"
                )

        label = reward.get("fallback_label", reward_title)
        for pattern, matched_label in self.triggers:
            match = pattern.search(user_input or "")
            if match:
                if "{word}" in matched_label:
                    captured_word = (match.groupdict().get("word") or "").strip(
                        " :-\"'.,!?"
                    )
                    if captured_word:
                        label = matched_label.format(word=captured_word)
                    else:
                        label = (
                            matched_label.replace(": {word}", "")
                            .replace("{word}", "")
                            .strip()
                        )
                else:
                    label = matched_label
                break

        label = (
            str(label)
            .replace("{user}", user_name.strip())
            .replace("{input}", (user_input or "").strip())
            .strip()
        )

        prefix, duration_raw = self._resolve_timer_settings(
            reward, is_sub=is_sub, tier=tier
        )
        duration_seconds = parse_duration_seconds(duration_raw)
        return prefix, duration_raw, label, duration_seconds

    def should_track_in_queue(self, reward_title: str) -> bool:
        """Returns True if the reward is configured in redeems.yaml and waits for fulfillment."""
        reward = self.rewards.get(reward_title.strip().lower())
        if not reward:
            return False
        expected_stage = reward.get("trigger_on", "fulfilled").strip().lower()
        return expected_stage == "fulfilled"

    def reload(self) -> tuple[int, int]:
        if not self.path.exists():
            print(f"[REDEEMS] Config file '{self.path}' not found; skipping load.")
            self.triggers = []
            self.rewards = {}
            return 0, 0

        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}

        self.triggers = [
            (re.compile(item["pattern"], re.IGNORECASE), item["label"])
            for item in raw.get("triggers", [])
            if item.get("pattern") and item.get("label")
        ]

        self.rewards = {
            item["match_title"].strip().lower(): item
            for item in raw.get("rewards", [])
            if item.get("match_title")
        }

        print(
            f"[REDEEMS] Loaded {len(self.rewards)} reward rule(s) "
            f"and {len(self.triggers)} trigger pattern(s) from {self.path}."
        )
        return len(self.rewards), len(self.triggers)
    def match_reward_and_trigger(
        self, reward_title: str, user_input: str = ""
    ) -> tuple[str | None, str | None]:
        """Returns (matched_rule_title, matched_regex_pattern) for logging."""
        key = reward_title.strip().lower()
        matched_rule = key if key in self.rewards else None
        matched_pattern = None
        for pattern, _ in self.triggers:
            if pattern.search(user_input or ""):
                matched_pattern = pattern.pattern
                break
        return matched_rule, matched_pattern

    @staticmethod
    def _resolve_timer_settings(
        reward: dict, is_sub: bool, tier: str | None
    ) -> tuple[str, str]:
        """Resolves (command_prefix, duration_value) based on subscriber status/tier."""
        prefix = str(reward.get("command_prefix", "!time")).strip()
        if is_sub and reward.get("sub_command_prefix"):
            prefix = str(reward["sub_command_prefix"]).strip()
        elif not is_sub and reward.get("non_sub_command_prefix"):
            prefix = str(reward["non_sub_command_prefix"]).strip()

        duration = None
        if is_sub:
            tier_durations = reward.get("tier_durations") or {}
            normalized_tiers = {str(k): v for k, v in tier_durations.items()}
            if tier and str(tier) in normalized_tiers:
                duration = normalized_tiers[str(tier)]
            elif "sub_duration_minutes" in reward:
                duration = reward["sub_duration_minutes"]
        else:
            if "non_sub_duration_minutes" in reward:
                duration = reward["non_sub_duration_minutes"]

        if duration is None:
            duration = reward.get("duration_minutes", 3)

        return prefix, str(duration).strip()

    async def build_command(
        self,
        redemption_id: str,
        reward_title: str,
        event_topic: str,  # "add" or "update"
        status: str,  # "unfulfilled", "fulfilled", "canceled"
        user_id: str = "",
        user_name: str = "",
        user_input: str = "",
        broadcaster_id: str | None = None,
    ) -> str | None:
        if status == "canceled":
            return None

        if redemption_id and redemption_id in self.processed_ids:
            return None

        reward = self.rewards.get(reward_title.strip().lower())
        if not reward:
            return None

        expected_stage = reward.get("trigger_on", "fulfilled").strip().lower()

        if expected_stage == "fulfilled":
            if status != "fulfilled":
                return None
        elif expected_stage == "add":
            if event_topic != "add":
                return None
        else:
            return None

        action_type = reward.get("type", "timer").strip().lower()
        result_cmd = None

        if action_type == "command":
            template = reward.get("command", "").strip()
            if template:
                result_cmd = template.format(
                    user=user_name.strip(),
                    input=(user_input or "").strip(),
                ).strip()

        elif action_type == "timer":
            resolved = await self.resolve_timer_preview(
                reward_title=reward_title,
                user_id=user_id,
                user_name=user_name,
                user_input=user_input,
                broadcaster_id=broadcaster_id,
            )
            if resolved:
                prefix, duration, label, _ = resolved
                result_cmd = f"{prefix} {duration} {label}".strip()

        if result_cmd and redemption_id:
            self.processed_ids.append(redemption_id)

        return result_cmd


redeem_config = RedeemConfig()