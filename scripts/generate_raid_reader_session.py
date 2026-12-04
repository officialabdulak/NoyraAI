from __future__ import annotations

import asyncio
import os

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    api_id = int(os.environ.get("TELEGRAM_API_ID", "0"))
    api_hash = os.environ.get("TELEGRAM_API_HASH", "0").strip()
    if api_id <= 0 or not api_hash or api_hash == "0":
        raise SystemExit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in your local environment first.")

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()
    print("\nAUTHORIZED TELEGRAM SESSION STRING (keep private):\n")
    print(client.session.save())
    print("\nCopy this value directly into Railway TELEGRAM_SESSION. Never share it or commit it.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
