from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import repository
from .db import pool

logger = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo("Africa/Lagos")
BROADCAST_LOCK_ID = 867530912

WEEKEND_MESSAGE = (
    "Happy weekend, everyone!\n\n"
    "Hope you all get some time to relax, recharge, and enjoy the weekend.\n\n"
    "Thank you for being part of Noyra AI. We appreciate you all.\n\n"
    "Have a wonderful weekend!"
)

WEEKEND_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[[
        InlineKeyboardButton(
            style="success",
            text="My Dashboard",
            callback_data="user_dashboard:open",
        ),
        InlineKeyboardButton(
            style="success",
            text="My Persona",
            callback_data="user_persona:open",
        ),
    ]]
)


def _next_weekend_send(now: datetime) -> datetime:
    local_now = now.astimezone(LOCAL_TZ)
    for offset in range(8):
        day = local_now.date() + timedelta(days=offset)
        if day.weekday() in (5, 6):
            candidate = datetime.combine(day, time(hour=8), tzinfo=LOCAL_TZ)
            if candidate > local_now:
                return candidate
    raise RuntimeError("Could not calculate the next weekend broadcast time")


async def _send_weekend_broadcast(bot: Bot, local_date: date) -> None:
    db = pool()
    async with db.acquire() as conn:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock($1)",
            BROADCAST_LOCK_ID,
        )
        if not locked:
            logger.info("Weekend broadcast is already running in another Noyra instance")
            return

        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS weekend_broadcast_deliveries (
                    local_date DATE NOT NULL,
                    telegram_id BIGINT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sent_at TIMESTAMPTZ,
                    PRIMARY KEY (local_date, telegram_id)
                )
                """
            )
            recipients = await repository.list_broadcast_recipients()
            delivered = 0
            failed = 0

            for telegram_id in recipients:
                status = await conn.fetchval(
                    """
                    SELECT status FROM weekend_broadcast_deliveries
                    WHERE local_date=$1 AND telegram_id=$2
                    """,
                    local_date,
                    int(telegram_id),
                )
                if status == "sent":
                    continue

                if status is None:
                    await conn.execute(
                        """
                        INSERT INTO weekend_broadcast_deliveries(local_date, telegram_id)
                        VALUES($1, $2)
                        ON CONFLICT (local_date, telegram_id) DO NOTHING
                        """,
                        local_date,
                        int(telegram_id),
                    )

                try:
                    await bot.send_message(
                        chat_id=int(telegram_id),
                        text=WEEKEND_MESSAGE,
                        reply_markup=WEEKEND_KEYBOARD,
                    )
                except Exception:
                    failed += 1
                    logger.info(
                        "Weekend broadcast could not be delivered to user %s",
                        telegram_id,
                        exc_info=True,
                    )
                else:
                    await conn.execute(
                        """
                        UPDATE weekend_broadcast_deliveries
                        SET status='sent', sent_at=NOW()
                        WHERE local_date=$1 AND telegram_id=$2
                        """,
                        local_date,
                        int(telegram_id),
                    )
                    delivered += 1

                await asyncio.sleep(0.04)

            logger.info(
                "Weekend broadcast finished for %s: delivered=%s failed=%s recipients=%s",
                local_date,
                delivered,
                failed,
                len(recipients),
            )
        finally:
            await conn.execute(
                "SELECT pg_advisory_unlock($1)",
                BROADCAST_LOCK_ID,
            )


async def weekend_broadcast_worker(bot: Bot) -> None:
    """Send the weekend greeting to active Noyra users at 08:00 Africa/Lagos."""
    while True:
        now = datetime.now(LOCAL_TZ)
        next_send = _next_weekend_send(now)
        delay = max(1.0, (next_send - now).total_seconds())
        logger.info(
            "Next Noyra weekend broadcast scheduled for %s Africa/Lagos",
            next_send.isoformat(),
        )
        await asyncio.sleep(delay)

        try:
            await _send_weekend_broadcast(bot, datetime.now(LOCAL_TZ).date())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Weekend broadcast run failed")
            await asyncio.sleep(60)
