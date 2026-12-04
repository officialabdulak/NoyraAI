from __future__ import annotations

import asyncio
import logging

from telethon import TelegramClient, events
from telethon.sessions import StringSession

from .config import get_settings
from . import repository
from .twitter import extract_tweet_links

logger = logging.getLogger(__name__)
_seen_links: set[str] = set()
_MAX_SEEN_LINKS = 2500


def reader_credentials_ready() -> bool:
    settings = get_settings()
    return bool(
        settings.TELEGRAM_API_ID > 0
        and settings.TELEGRAM_API_HASH
        and settings.TELEGRAM_API_HASH != "0"
        and settings.TELEGRAM_SESSION
        and settings.TELEGRAM_SESSION != "0"
    )


async def raid_reader_worker(bot) -> None:
    """Super-admin-controlled personal-account listener; sends tweet links to the Noyra bot DM."""
    settings = get_settings()
    if not reader_credentials_ready():
        logger.info("Raid Reader is waiting for Telegram API/session credentials")
        return

    try:
        bot_identity = await bot.get_me()
        bot_username = str(bot_identity.username or "").strip()
        if not bot_username:
            logger.error("Raid Reader cannot start: Noyra bot username is unavailable")
            return
    except Exception:
        logger.exception("Raid Reader could not resolve the Noyra bot username")
        return

    while True:
        enabled = (await repository.get_bot_setting("raid_reader_enabled", "false")).lower() == "true"
        if not enabled:
            await asyncio.sleep(8)
            continue

        client = TelegramClient(
            StringSession(settings.TELEGRAM_SESSION),
            settings.TELEGRAM_API_ID,
            settings.TELEGRAM_API_HASH,
            connection_retries=5,
            auto_reconnect=True,
        )

        try:
            await client.connect()
            if not await client.is_user_authorized():
                logger.error("Raid Reader session is not authorized; create an authorized session string first")
                await client.disconnect()
                await repository.set_bot_setting("raid_reader_enabled", "false")
                await asyncio.sleep(8)
                continue

            logger.info("Raid Reader personal account connected")

            @client.on(events.NewMessage)
            async def handle_raid_message(event):
                try:
                    if not (event.is_group or event.is_channel):
                        return
                    message = event.message
                    candidates = [message.message or ""]
                    for row in (getattr(message, "buttons", None) or []):
                        for button in row:
                            url = getattr(button, "url", None)
                            if url:
                                candidates.append(str(url))
                    raw = "\n".join(candidates)
                    links = extract_tweet_links(raw, include_duplicates=False)
                    if not links:
                        return
                    for link in links:
                        if link in _seen_links:
                            continue
                        _seen_links.add(link)
                        if len(_seen_links) > _MAX_SEEN_LINKS:
                            _seen_links.clear()
                            _seen_links.add(link)
                        await client.send_message(bot_username, link)
                        logger.info("Raid Reader forwarded an X link to Noyra from chat %s", event.chat_id)
                except Exception:
                    logger.exception("Raid Reader failed while handling a group message")

            while client.is_connected():
                enabled_now = (await repository.get_bot_setting("raid_reader_enabled", "false")).lower() == "true"
                if not enabled_now:
                    break
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Raid Reader connection failed; it will retry")
        finally:
            try:
                await client.disconnect()
            except Exception:
                logger.warning("Raid Reader disconnect failed", exc_info=True)

        await asyncio.sleep(8)
