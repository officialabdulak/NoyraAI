from __future__ import annotations

import asyncio
import logging
import uuid

from .db import pool
from . import bookmarks, likes, repost

logger = logging.getLogger(__name__)

# These are the exact historical orders identified in the imported production
# dataset as having been marked notified by the old edit-only alert behavior.
# Never widen this list to all historical orders: only these known missed alerts
# are eligible for the one-time replay.
_REPLAY_TARGETS = (
    ("likes", "44b7f9df-7363-4f36-80c1-da82ae1c67d4", "completed"),
    ("likes", "553ace89-119f-4f47-944b-021408fe16b0", "completed"),
    ("likes", "0bbe92dc-bdbc-4a7b-be6c-604573f58efd", "completed"),
    ("likes", "9a202d42-2c6a-466a-8804-3017df3690d4", "completed"),
    ("likes", "aeb00808-bc71-419e-88b8-bf56d15df453", "completed"),
    ("likes", "d782dda9-902b-4152-aa28-d9fa3845a409", "completed"),
    ("likes", "8a1d9f00-e532-4b28-9b43-29a9038daced", "completed"),
    ("likes", "263c0bed-a5de-4202-a63b-dc68e476cbe0", "completed"),
    ("repost", "2f975c6d-85ec-40a8-b693-a9b5b69db834", "completed"),
    ("repost", "f26c3bd2-c49c-4ecd-b851-e33ef489e3b4", "refunded"),
    ("repost", "ac6e766d-0cc6-473c-b907-5f30f241b091", "refunded"),
    ("repost", "b498fda4-9738-4782-a9bd-11b9c98602c3", "refunded"),
    ("bookmarks", "8bea4555-31d8-461c-a354-dae3b6250ec7", "completed"),
    ("bookmarks", "d7074aa8-876c-4a35-b27e-e19bb5d621d7", "completed"),
    ("bookmarks", "85a1e42f-cf2b-4414-95cb-eadf750195a5", "completed"),
    ("bookmarks", "edb3eaf3-148f-4423-8243-3ae1e67948e6", "completed"),
    ("bookmarks", "4577c991-2a29-4444-b836-1ced4ecec652", "completed"),
    ("bookmarks", "7de55079-d4d5-4bf3-93b0-b874f57722a8", "completed"),
    ("bookmarks", "528f8c36-4397-4cbd-81eb-7a68625d9636", "completed"),
    ("bookmarks", "d9169b93-bcc2-4790-aca5-385f19c87cd9", "completed"),
    ("bookmarks", "ed9ef8e7-25cd-462d-bf46-6f4dc5525911", "completed"),
)

_MODULES = {
    "likes": (likes, "x_likes_orders"),
    "repost": (repost, "x_repost_orders"),
    "bookmarks": (bookmarks, "x_bookmarks_orders"),
}


async def ensure_missed_alert_replay_jobs() -> int:
    """Create a durable, narrowly scoped queue only when every target exists."""
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS x_boost_notification_replay_jobs (
            service TEXT NOT NULL,
            order_id UUID NOT NULL,
            notification_type TEXT NOT NULL CHECK (notification_type IN ('completed','refunded')),
            attempts INTEGER NOT NULL DEFAULT 0,
            claimed_at TIMESTAMPTZ,
            sent_at TIMESTAMPTZ,
            last_error TEXT,
            PRIMARY KEY (service, order_id)
        )
    """)

    # The app's own DATABASE_URL is authoritative. Do not assume the separately
    # inspected Neon branch is the same endpoint Railway is using.
    counts = {}
    for service, (_, table) in _MODULES.items():
        ids = [uuid.UUID(order_id) for name, order_id, _ in _REPLAY_TARGETS if name == service]
        counts[service] = int(await pool().fetchval(
            f"SELECT COUNT(*) FROM {table} WHERE id = ANY($1::uuid[])", ids
        ) or 0)
    expected = {service: sum(1 for name, _, _ in _REPLAY_TARGETS if name == service)
                for service in _MODULES}
    if counts != expected:
        logger.error(
            "Missed boost alert replay paused: expected target records %s, found %s. "
            "No alerts were sent and no order records were changed.",
            expected, counts,
        )
        return 0

    for service, order_id, notification_type in _REPLAY_TARGETS:
        await pool().execute(
            """INSERT INTO x_boost_notification_replay_jobs
                   (service, order_id, notification_type)
               VALUES ($1,$2,$3)
               ON CONFLICT (service, order_id) DO NOTHING""",
            service, uuid.UUID(order_id), notification_type,
        )
    pending = int(await pool().fetchval(
        "SELECT COUNT(*) FROM x_boost_notification_replay_jobs WHERE sent_at IS NULL"
    ) or 0)
    logger.info("Missed boost alert replay queue ready: %s unsent historical alerts", pending)
    return pending


async def missed_alert_replay_worker(active_bot) -> None:
    """Send each approved historical alert once, with durable retries."""
    while True:
        job = None
        try:
            job = await pool().fetchrow("""
                WITH next_job AS (
                    SELECT service, order_id, notification_type
                    FROM x_boost_notification_replay_jobs
                    WHERE sent_at IS NULL
                      AND (claimed_at IS NULL OR claimed_at < NOW() - INTERVAL '10 minutes')
                    ORDER BY service, order_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE x_boost_notification_replay_jobs AS jobs
                SET claimed_at=NOW(), attempts=attempts+1
                FROM next_job
                WHERE jobs.service=next_job.service AND jobs.order_id=next_job.order_id
                RETURNING jobs.service, jobs.order_id, jobs.notification_type
            """)
            if not job:
                pending = int(await pool().fetchval(
                    "SELECT COUNT(*) FROM x_boost_notification_replay_jobs WHERE sent_at IS NULL"
                ) or 0)
                if pending == 0:
                    logger.info("Missed boost alert replay completed")
                    return
                await asyncio.sleep(15)
                continue

            service = str(job["service"])
            module, table = _MODULES[service]
            order = await pool().fetchrow(
                f"SELECT * FROM {table} WHERE id=$1", job["order_id"]
            )
            expected_status = str(job["notification_type"])
            if not order or str(order["status"]).lower() != expected_status:
                raise RuntimeError(
                    f"Replay target status mismatch for {service} order "
                    f"{str(job['order_id'])[:8]}"
                )

            await module._notify(
                active_bot, dict(order), completed=(expected_status == "completed")
            )
            await pool().execute("""
                UPDATE x_boost_notification_replay_jobs
                SET sent_at=NOW(), claimed_at=NULL, last_error=NULL
                WHERE service=$1 AND order_id=$2 AND sent_at IS NULL
            """, service, job["order_id"])
            logger.info(
                "Replayed missed %s %s alert for order %s",
                service, expected_status, str(job["order_id"])[:8],
            )
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Missed boost alert replay attempt failed")
            if "job" in locals() and job:
                await pool().execute("""
                    UPDATE x_boost_notification_replay_jobs
                    SET claimed_at=NULL, last_error=$3
                    WHERE service=$1 AND order_id=$2 AND sent_at IS NULL
                """, str(job["service"]), job["order_id"], str(exc)[:1000])
            await asyncio.sleep(30)
