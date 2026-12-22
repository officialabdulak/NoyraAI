from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot

from .config import get_settings
from .db import close, connect
from .secure_config import load_encrypted_settings
from . import bookmarks, likes, repost, subscriptions
from .notifications import notification_worker, subscriber_allowance_reset_worker
from .trial_credits import trial_expiry_worker
from .weekend_broadcast import weekend_broadcast_worker
from .feature_announcement import feature_announcement_worker
from .noyra_engage_broadcast import noyra_engage_broadcast_worker
from .x_views_delivery import x_views_delivery_worker
from .provider_balance_monitor import ensure_schema as ensure_provider_balance_schema
from .provider_balance_monitor import provider_balance_monitor_worker
from .referral_campaigns import ensure_schema as ensure_referral_campaign_schema

logger = logging.getLogger(__name__)


async def run_workers() -> None:
    """Run one isolated secondary worker group without Telegram polling."""
    group = os.getenv("NOYRA_WORKER_GROUP", "all").strip().lower()
    if group not in {"all", "a", "b"}:
        raise ValueError("NOYRA_WORKER_GROUP must be 'a', 'b', or 'all'")

    settings = get_settings()
    await connect(settings.DATABASE_URL, initialize_schema=False)
    bot: Bot | None = None
    tasks: list[asyncio.Task] = []

    try:
        await load_encrypted_settings()
        settings = get_settings()
        bot = Bot(token=settings.BOT_TOKEN)

        # Keep worker-owned schemas ready without running the full application
        # migration set a second time on this separate process.
        await subscriptions.ensure_schema()
        await ensure_referral_campaign_schema()
        await bookmarks.ensure_schema()
        await likes.ensure_schema()
        await repost.ensure_schema()
        await ensure_provider_balance_schema()

        group_a = (
            ("noyra-random-notifications", notification_worker(bot)),
            ("noyra-trial-credit-expiry", trial_expiry_worker(bot)),
            ("noyra-subscriber-allowance-reset", subscriber_allowance_reset_worker(bot)),
            ("noyra-weekend-broadcast", weekend_broadcast_worker(bot)),
            ("noyra-feature-announcement", feature_announcement_worker(bot)),
            ("noyra-engage-broadcast", noyra_engage_broadcast_worker(bot)),
        )
        group_b = (
            ("noyra-x-views-delivery", x_views_delivery_worker(bot)),
            ("noyra-x-bookmarks-delivery", bookmarks.bookmarks_delivery_worker(bot)),
            ("noyra-x-likes-delivery", likes.likes_delivery_worker(bot)),
            ("noyra-x-repost-delivery", repost.repost_delivery_worker(bot)),
            ("noyra-provider-balance-monitor", provider_balance_monitor_worker(bot)),
        )
        workers = group_a + group_b if group == "all" else group_a if group == "a" else group_b

        for name, coroutine in workers:
            tasks.append(asyncio.create_task(coroutine, name=name))
            logger.info("Started secondary worker: %s", name)

        logger.info("Noyra secondary worker group %s started (%s workers)", group, len(tasks))
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if bot is not None:
            await bot.session.close()
        await close()
        logger.info("Noyra secondary worker process stopped")


def main() -> None:
    logging.basicConfig(
        level=get_settings().LOG_LEVEL.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(run_workers())


if __name__ == "__main__":
    main()
