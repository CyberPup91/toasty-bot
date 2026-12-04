import asyncio
from bot.main import run

if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\n[BOT STOPPED] Exiting safely.")