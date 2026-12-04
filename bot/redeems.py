import re
from pathlib import Path
from collections import deque
import aiohttp
import yaml

from bot import config
from bot.twitch_api import get_subscriber_status


class RedeemConfig:
    def __init__(self, path: str = config.REDEEMS_CONFIG_PATH):
        self.path = Path(path)
        self.triggers: list[tuple[re.Pattern, str]] = []
        self.rewards: dict[str, dict] = {}
        self.processed_ids: deque[str] = deque(maxlen=500)
        self.reload()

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
        event_topic: str,      # "add" or "update"
        status: str,           # "unfulfilled", "fulfilled", "canceled"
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
                async with aiohttp.ClientSession() as session:
                    is_sub, tier = await get_subscriber_status(
                        session=session,
                        client_id=config.get_broadcaster_client_id(),
                        broadcaster_id=str(broadcaster_id),
                        user_id=str(user_id),
                    )
                print(
                    f"[REDEEM SUB CHECK] user={user_name} ({user_id}) -> "
                    f"is_sub={is_sub}, tier={tier}"
                )

            label = reward.get("fallback_label", reward_title)
            for pattern, matched_label in self.triggers:
                match = pattern.search(user_input or "")
                if match:
                    if "{word}" in matched_label:
                        captured_word = (match.groupdict().get("word") or "").strip(" :-\"'.,!?")
                        if captured_word:
                            label = matched_label.format(word=captured_word)
                        else:
                            label = matched_label.replace(": {word}", "").replace("{word}", "").strip()
                    else:
                        label = matched_label
                    break

            label = (
                str(label)
                .replace("{user}", user_name.strip())
                .replace("{input}", (user_input or "").strip())
                .strip()
            )

            prefix, duration = self._resolve_timer_settings(
                reward, is_sub=is_sub, tier=tier
            )
            result_cmd = f"{prefix} {duration} {label}".strip()

        if result_cmd and redemption_id:
            self.processed_ids.append(redemption_id)

        return result_cmd


redeem_config = RedeemConfig()