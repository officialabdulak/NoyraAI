from __future__ import annotations

import asyncio
import logging
import os

from .memory_guard import memory_emergency_guard

from aiogram import Bot

from .config import get_settings
from .db import close, connect, pool
from .secure_config import get_encrypted_setting, load_encrypted_settings, load_service_runtime_settings, persist_bot_token

logger = logging.getLogger(__name__)

WORKER_POOL_MAX_SIZE = 4

WORKER_START_OFFSETS = {
    "a_xviews0": {
        "noyra-x-views-delivery": 0,
        "noyra-random-notifications": 25,
        "noyra-trial-credit-expiry": 50,
        "noyra-subscriber-allowance-reset": 75,
        "noyra-weekend-broadcast": 100,
        "noyra-feature-announcement": 125,
        "noyra-engage-broadcast": 150,
    },
    "b2_xviews1": {
        "noyra-x-views-delivery": 0,
        "noyra-x-likes-delivery": 45,
        "noyra-x-repost-delivery": 90,
        "noyra-x-comments-delivery": 135,
    },
    "bookmarks_xviews2": {
        "noyra-x-views-delivery": 0,
        "noyra-x-bookmarks-delivery": 60,
    },
    "provider_notifications": {
        "noyra-x-views-delivery": 0,
        "noyra-provider-balance-monitor": 0,
        "noyra-random-notifications": 25,
        "noyra-trial-credit-expiry": 50,
        "noyra-subscriber-allowance-reset": 75,
        "noyra-x-likes-delivery": 45,
    },
    "bookmarks_xviews2_campaigns": {
        "noyra-x-views-delivery": 0,
        "noyra-x-bookmarks-delivery": 60,
        "noyra-x-repost-delivery": 90,
        "noyra-weekend-broadcast": 100,
        "noyra-feature-announcement": 125,
        "noyra-engage-broadcast": 150,
    },
    "xviews_shard0_trial": {"noyra-x-views-delivery": 0, "noyra-trial-credit-expiry": 50},
    "xviews_shard2_notifications": {"noyra-x-views-delivery": 0, "noyra-random-notifications": 25},
    "bookmarks_xviews2_campaigns_allowance": {
        "noyra-x-views-delivery": 0,
        "noyra-x-bookmarks-delivery": 60,
        "noyra-x-repost-delivery": 90,
        "noyra-weekend-broadcast": 100,
        "noyra-feature-announcement": 125,
        "noyra-engage-broadcast": 150,
        "noyra-subscriber-allowance-reset": 75,
    },
}


async def _run_staggered_worker(name: str, coroutine_factory, delay_seconds: int) -> None:
    if delay_seconds > 0:
        logger.info("Worker %s staggered by %s seconds", name, delay_seconds)
        await asyncio.sleep(delay_seconds)
    await coroutine_factory()


async def _wait_for_workers(tasks: list[asyncio.Task]) -> None:
    """Ignore deliberate task cancellations while still surfacing real worker failures."""
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(
            pending, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            if task.cancelled():
                logger.warning("Worker %s was intentionally stopped", task.get_name())
                continue
            error = task.exception()
            if error is not None:
                raise error


async def _worker_memory_telemetry() -> None:
    """Log database pool occupancy without issuing database queries."""
    while True:
        try:
            db_pool = pool()
            logger.info(
                "[WORKER_POOL] size=%s idle=%s",
                db_pool.get_size(),
                db_pool.get_idle_size(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Worker pool telemetry failed", exc_info=True)
        await asyncio.sleep(300)

SUPPORTED_GROUPS = {"all", "a", "b1", "b2", "b", "xviews", "xviews0", "xviews1", "xviews2", "bookmarks", "a_xviews0", "b2_xviews1", "bookmarks_xviews2", "bookmarks_xviews2_campaigns", "provider_balance", "provider_notifications", "provider_notifications_core", "xviews_shard0", "xviews_shard1", "xviews_shard2", "xviews_shard0_trial", "xviews_shard2_notifications", "bookmarks_xviews2_campaigns_allowance", "idle"}


def _worker_group() -> str:
    group = os.getenv("NOYRA_WORKER_GROUP", "all").strip().lower()
    if group not in SUPPORTED_GROUPS:
        raise ValueError(
            "NOYRA_WORKER_GROUP must be 'a', 'b1', 'b2', 'b', "
            "'xviews', 'xviews0', 'xviews1', 'xviews2', 'bookmarks', 'a_xviews0', 'b2_xviews1', 'bookmarks_xviews2', 'provider_balance', 'provider_notifications', 'bookmarks_xviews2_campaigns', 'xviews_shard0', 'xviews_shard1', or 'idle'"
        )
    return group


def _xviews_shard_config(group: str) -> tuple[int, int]:
    """Return the deterministic X Views partition for this worker group."""
    three_way = {
        "a_xviews0": 0,
        "b2_xviews1": 1,
        "xviews_shard0": 0,
        "xviews_shard1": 1,
        "xviews_shard2": 2,
        "provider_notifications": 1,
        "bookmarks_xviews2": 2,
        "bookmarks_xviews2_campaigns": 3,
        "provider_notifications_core": 1,
        "xviews_shard0_trial": 0,
        "xviews_shard2_notifications": 2,
        "bookmarks_xviews2_campaigns_allowance": 3,
        "xviews2": 2,
    }
    if group in three_way:
        return 4, three_way[group]
    if group in {"xviews0", "xviews1"}:
        return 2, 1 if group == "xviews1" else 0
    return 1, 0


async def run_workers() -> None:
    """Run one isolated secondary worker group without Telegram polling."""
    settings = get_settings()
    await connect(settings.DATABASE_URL, initialize_schema=False, max_size=WORKER_POOL_MAX_SIZE)
    bot: Bot | None = None
    tasks: list[asyncio.Task] = []
    telemetry_task: asyncio.Task | None = None

    try:
        await load_encrypted_settings()
        settings = get_settings()
        service_runtime = await load_service_runtime_settings()
        if "NOYRA_WORKER_GROUP" in service_runtime:
            os.environ["NOYRA_WORKER_GROUP"] = str(service_runtime["NOYRA_WORKER_GROUP"])
        workers_enabled = str(service_runtime.get("NOYRA_WORKERS_ENABLED", "true")).strip().lower() == "true"
        for setting_key in ("GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"):
            if setting_key in service_runtime:
                setattr(settings, setting_key, str(service_runtime[setting_key]).strip().lower() == "true")
        if not workers_enabled:
            # A disabled replica keeps its configured worker group in Neon but runs idle.
            settings.GAS_RECONCILIATION_WORKER_ENABLED = False
            os.environ["NOYRA_WORKER_GROUP"] = "idle"
        group = _worker_group()
        bot = Bot(token=settings.BOT_TOKEN)
        try:
            await bot.get_me()
        except Exception:
            environment_bot_token = os.environ.get("BOT_TOKEN", "").strip()
            fallback_token = ""
            fallback_source = ""
            if environment_bot_token and environment_bot_token != "0" and environment_bot_token != settings.BOT_TOKEN:
                fallback_token = environment_bot_token
                fallback_source = "Railway"
            else:
                try:
                    saved_token = str(await get_encrypted_setting("BOT_TOKEN", "") or "").strip()
                except Exception:
                    saved_token = ""
                if saved_token and saved_token != "0" and saved_token != settings.BOT_TOKEN:
                    fallback_token = saved_token
                    fallback_source = "Neon"
            if not fallback_token:
                await bot.session.close()
                logger.exception("Neon/Railway BOT_TOKEN validation failed on worker service")
                raise RuntimeError("Worker Telegram bot token validation failed.") from None
            await bot.session.close()
            bot = Bot(token=fallback_token)
            try:
                await bot.get_me()
            except Exception:
                await bot.session.close()
                logger.exception("Fallback Telegram bot token could not be validated on worker service")
                raise RuntimeError("Worker Telegram bot token validation failed.") from None
            settings.BOT_TOKEN = fallback_token
            if fallback_source == "Railway":
                await persist_bot_token(fallback_token)
                logger.warning("Worker is using validated Railway BOT_TOKEN fallback; Neon token backup was refreshed.")
            else:
                logger.warning("Worker is using previously saved Neon BOT_TOKEN after Railway token validation failed.")
        environment_bot_token = os.environ.get("BOT_TOKEN", "").strip()
        if environment_bot_token and environment_bot_token != "0" and settings.BOT_TOKEN == environment_bot_token:
            try:
                saved_token = await get_encrypted_setting("BOT_TOKEN")
            except Exception:
                saved_token = None
            if saved_token != environment_bot_token:
                await persist_bot_token(environment_bot_token)
        workers = []

        # Gas reconciliation runs as one deterministic shard on each assigned
        # secondary service. Keep it independently gated from the user-facing Gas UI.
        gas_service_name = os.environ.get("RAILWAY_SERVICE_NAME", "").strip().lower()
        gas_shards = {"noyraai2": 0, "noyraai3": 1, "noyraai4": 2, "noyraai5": 3}
        gas_shard_id = gas_shards.get(gas_service_name)
        if settings.GAS_RECONCILIATION_WORKER_ENABLED and gas_shard_id is not None:
            from .bot import gas_reconciliation_worker

            workers.append((
                f"noyra-gas-reconciliation-shard-{gas_shard_id}",
                lambda: gas_reconciliation_worker(bot, shard_id=gas_shard_id, shard_count=4),
            ))
            logger.info(
                "[GAS] Reconciliation shard scheduled: service=%s shard=%s/4",
                gas_service_name, gas_shard_id + 1,
            )
        else:
            logger.info(
                "[GAS] Reconciliation worker remains disabled: enabled=%s service=%s",
                settings.GAS_RECONCILIATION_WORKER_ENABLED,
                gas_service_name or "unknown",
            )

        if group == "idle":
            logger.info("Noyra secondary worker group idle; waiting without processing orders")
            await asyncio.Event().wait()

        # Import and initialize only the modules required by this replica.
        # This keeps isolated worker processes from loading unrelated services.
        if group in {"all", "a", "a_xviews0"}:
            from . import subscriptions
            from .notifications import notification_worker, subscriber_allowance_reset_worker
            from .trial_credits import trial_expiry_worker
            from .weekend_broadcast import weekend_broadcast_worker
            from .feature_announcement import feature_announcement_worker
            from .noyra_engage_broadcast import noyra_engage_broadcast_worker
            from .referral_campaigns import ensure_schema as ensure_referral_campaign_schema

            await subscriptions.ensure_schema()
            await ensure_referral_campaign_schema()
            workers.extend((
                ("noyra-random-notifications", lambda: notification_worker(bot)),
                ("noyra-trial-credit-expiry", lambda: trial_expiry_worker(bot)),
                ("noyra-subscriber-allowance-reset", lambda: subscriber_allowance_reset_worker(bot)),
                ("noyra-weekend-broadcast", lambda: weekend_broadcast_worker(bot)),
                ("noyra-feature-announcement", lambda: feature_announcement_worker(bot)),
                ("noyra-engage-broadcast", lambda: noyra_engage_broadcast_worker(bot)),
            ))

        if group == "provider_notifications":
            from . import subscriptions
            from .notifications import notification_worker, subscriber_allowance_reset_worker
            from .trial_credits import trial_expiry_worker
            from .referral_campaigns import ensure_schema as ensure_referral_campaign_schema

            await subscriptions.ensure_schema()
            await ensure_referral_campaign_schema()
            workers.extend((
                ("noyra-random-notifications", lambda: notification_worker(bot)),
                ("noyra-trial-credit-expiry", lambda: trial_expiry_worker(bot)),
                ("noyra-subscriber-allowance-reset", lambda: subscriber_allowance_reset_worker(bot)),
            ))

        if group == "xviews_shard0_trial":
            from .trial_credits import trial_expiry_worker
            workers.append(("noyra-trial-credit-expiry", lambda: trial_expiry_worker(bot)))

        if group == "xviews_shard2_notifications":
            from .notifications import notification_worker
            workers.append(("noyra-random-notifications", lambda: notification_worker(bot)))

        if group == "bookmarks_xviews2_campaigns_allowance":
            from .notifications import subscriber_allowance_reset_worker
            workers.append(("noyra-subscriber-allowance-reset", lambda: subscriber_allowance_reset_worker(bot)))

        if group in {"all", "b1", "b", "xviews", "xviews0", "xviews1", "xviews2", "a_xviews0", "b2_xviews1", "bookmarks_xviews2", "bookmarks_xviews2_campaigns", "bookmarks_xviews2_campaigns_allowance", "xviews_shard0", "xviews_shard1", "xviews_shard2", "provider_notifications", "provider_notifications_core", "xviews_shard0_trial", "xviews_shard2_notifications"}:
            from .x_views_delivery import x_views_delivery_worker

            shard_count, shard_index = _xviews_shard_config(group)
            workers.append(
                ("noyra-x-views-delivery", lambda: x_views_delivery_worker(
                    bot, shard_count=shard_count, shard_index=shard_index
                ))
            )

        if group in {"all", "b1", "b", "bookmarks", "bookmarks_xviews2", "bookmarks_xviews2_campaigns", "bookmarks_xviews2_campaigns_allowance"}:
            from . import bookmarks

            await bookmarks.ensure_schema()
            workers.append(
                ("noyra-x-bookmarks-delivery", lambda: bookmarks.bookmarks_delivery_worker(bot))
            )

        if group in {"all", "b2", "b"}:
            from . import likes, repost, x_comments
            from .provider_balance_monitor import (
                ensure_schema as ensure_provider_balance_schema,
                provider_balance_monitor_worker,
            )

            await likes.ensure_schema()
            await repost.ensure_schema()
            await x_comments.ensure_schema()
            await ensure_provider_balance_schema()
            workers.extend((
                ("noyra-x-likes-delivery", lambda: likes.likes_delivery_worker(bot)),
                ("noyra-x-repost-delivery", lambda: repost.repost_delivery_worker(bot)),
                ("noyra-x-comments-delivery", lambda: x_comments.x_comments_delivery_worker(bot)),
                ("noyra-provider-balance-monitor", lambda: provider_balance_monitor_worker(bot)),
            ))

        if group == "b2_xviews1":
            from . import likes, repost, x_comments

            await likes.ensure_schema()
            await repost.ensure_schema()
            await x_comments.ensure_schema()
            workers.extend((
                ("noyra-x-likes-delivery", lambda: likes.likes_delivery_worker(bot)),
                ("noyra-x-repost-delivery", lambda: repost.repost_delivery_worker(bot)),
                ("noyra-x-comments-delivery", lambda: x_comments.x_comments_delivery_worker(bot)),
            ))

        if group == "provider_balance":
            from .provider_balance_monitor import (
                ensure_schema as ensure_provider_balance_schema,
                provider_balance_monitor_worker,
            )

            await ensure_provider_balance_schema()
            workers.append(
                ("noyra-provider-balance-monitor", lambda: provider_balance_monitor_worker(bot))
            )

        if group in {"provider_notifications", "provider_notifications_core"}:
            from . import likes
            from .provider_balance_monitor import (
                ensure_schema as ensure_provider_balance_schema,
                provider_balance_monitor_worker,
            )

            await likes.ensure_schema()
            await ensure_provider_balance_schema()
            workers.extend((
                ("noyra-x-likes-delivery", lambda: likes.likes_delivery_worker(bot)),
                ("noyra-provider-balance-monitor", lambda: provider_balance_monitor_worker(bot)),
            ))

        if group in {"bookmarks_xviews2_campaigns", "bookmarks_xviews2_campaigns_allowance"}:
            from . import repost
            from .weekend_broadcast import weekend_broadcast_worker
            from .feature_announcement import feature_announcement_worker
            from .noyra_engage_broadcast import noyra_engage_broadcast_worker

            await repost.ensure_schema()
            workers.extend((
                ("noyra-x-repost-delivery", lambda: repost.repost_delivery_worker(bot)),
                ("noyra-weekend-broadcast", lambda: weekend_broadcast_worker(bot)),
                ("noyra-feature-announcement", lambda: feature_announcement_worker(bot)),
                ("noyra-engage-broadcast", lambda: noyra_engage_broadcast_worker(bot)),
            ))

        offsets = WORKER_START_OFFSETS.get(group, {})
        for name, coroutine_factory in workers:
            delay = int(offsets.get(name, 0))
            tasks.append(asyncio.create_task(
                _run_staggered_worker(name, coroutine_factory, delay),
                name=name,
            ))
            logger.info("Scheduled secondary worker: %s (startup offset=%ss)", name, delay)

        telemetry_task = asyncio.create_task(
            memory_emergency_guard(tasks, service_name=f"worker:{group}"),
            name="noyra-memory-emergency-guard",
        )
        logger.info("Noyra secondary worker group %s started (%s workers)", group, len(tasks))
        await _wait_for_workers(tasks)
    finally:
        if telemetry_task is not None and not telemetry_task.done():
            telemetry_task.cancel()
            await asyncio.gather(telemetry_task, return_exceptions=True)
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
