# Toasty Bot — Modular Architecture Guide

`toasty_bot.py` is now a lightweight entrypoint that launches `bot.main.run()`. All core subsystems live inside the `bot/` package with clear, one-way dependencies so future features (such as an `aiohttp.web` config dashboard) can import only what they need.

---

## Directory & Module Map

```text
toasty-bot/
├── toasty_bot.py          # Entrypoint wrapper (preserves existing Docker CMD)
├── modular.md             # This architecture reference
├── bot_data.db            # SQLite persistence (raids, commands, auto-SO, stream state)
├── redeems.yaml           # Declarative Channel Point rules & regex triggers
├── .env                   # Secrets, OAuth tokens, and channel/form IDs
└── bot/
    ├── __init__.py
    ├── config.py          # Environment variables, permissions, and runtime globals
    ├── db.py              # SQLite schema & CRUD helpers
    ├── auth.py            # OAuth token lifecycle (Bot, Broadcaster, App) & ID resolution
    ├── twitch_api.py      # Low-level Twitch Helix & IRC transport wrappers
    ├── rewards.py         # Channel Point custom reward CRUD & key=value parser
    ├── redeems.py         # YAML redemption rule engine (RedeemConfig)
    ├── raids.py           # Raid summaries, Discord webhook, Google Sheets, raid scouting
    ├── commands.py        # Chat & whisper command router ($reward, $cmd, $so, etc.)
    ├── eventsub.py        # Dual EventSub WebSockets & 60s stream live-state monitor
    └── main.py            # IRC loop, auto-shoutout trigger, and asyncio task lifecycle