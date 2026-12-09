from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import repository
from .db import pool

logger = logging.getLogger(__name__)

# A dedicated campaign keeps this announcement's delivery history separate
# from every other manual or automated Noyra broadcast.
BROADCAST_LOCK_ID = 867530913
INITIAL_RUN_KEY = "initial"

ANNOUNCEMENT_TEXT = (
    "<b>Noyra AI — More Ways to Get Things Done</b>\n\n"
    "Noyra AI now supports more features to make managing your X replies and credits easier.\n\n"
    "• <b>Noyra Support</b> — Get help directly through the bot.\n"
    "• <b>Naira Pay</b> — Buy credits with local payments.\n"
    "• <b>X Views</b> — Purchase views for your X posts.\n"
    "• <b>Custom Prompts</b> — Personalize how your replies are generated.\n"
    "• <b>Credits Transfer</b> — Send credits to other users.\n"
    "• <b>TXT Link Uploads</b> — Submit multiple X links using a <code>.txt</code> file.\n"
    "• <b>And more features</b> to make your experience smoother.\n\n"
    "Open your dashboard and explore what's available!\n\n"
    "Thank you for using Noyra AI."
)

ANNOUNCEMENT_KEYBOARD = InlineKeyboardMarkup(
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


def _next_monday_0900_utc(now: datetime) -> datetime:
    now = now.astimezone(timezone.utc)
    days_until_monday = (0 - now.weekday()) % 7
    candidate_date = now.date() + timedelta(days=days_until_monday)
    candidate = datetime.combine(candidate_date, time(hour=9), tzinfo=timezone.utc)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


async def _send_announcement_run(bot: Bot, run_key: str) -> None:
    db = pool()
    async with db.acquire() as conn:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock($1)",
            BROADCAST_LOCK_ID,
        )
        if not locked:
            logger.info("Noyra feature announcement run %s is already active", run_key)
            return

        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feature_announcement_deliveries (
                    run_key TEXT NOT NULL,
                    telegram_id BIGINT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sent_at TIMESTAMPTZ,
                    last_error TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (run_key, telegram_id)
                )
                """
            )

            recipients = await repository.list_broadcast_recipients()
            for telegram_id in recipients:
                await conn.execute(
                    """
                    INSERT INTO feature_announcement_deliveries(run_key, telegram_id)
                    VALUES($1, $2)
                    ON CONFLICT (run_key, telegram_id) DO NOTHING
                    """,
                    run_key,
                    int(telegram_id),
                )

            pending = await conn.fetch(
                """
                SELECT telegram_id
                FROM feature_announcement_deliveries
                WHERE run_key=$1 AND status <> 'sent'
                ORDER BY telegram_id
                """,
                run_key,
            )

            delivered = 0
            failed = 0
            for row in pending:
                telegram_id = int(row["telegram_id"])
                try:
                    await bot.send_message(
                        chat_id=telegram_id,
                        text=ANNOUNCEMENT_TEXT,
                        parse_mode=ParseMode.HTML,
                        reply_markup=ANNOUNCEMENT_KEYBOARD,
                        disable_web_page_preview=True,
                    )
                except Exception as exc:
                    failed += 1
                    await conn.execute(
                        """
                        UPDATE feature_announcement_deliveries
                        SET status='pending', last_error=$3, updated_at=NOW()
                        WHERE run_key=$1 AND telegram_id=$2
                        """,
                        run_key,
                        telegram_id,
                        str(exc)[:1000],
                    )
                    logger.info(
                        "Feature announcement %s could not be delivered to user %s",
                        run_key,
                        telegram_id,
                        exc_info=True,
                    )
                else:
                    delivered += 1
                    await conn.execute(
                        """
                        UPDATE feature_announcement_deliveries
                        SET status='sent', sent_at=NOW(), last_error=NULL, updated_at=NOW()
                        WHERE run_key=$1 AND telegram_id=$2
                        """,
                        run_key,
                        telegram_id,
                    )
                await asyncio.sleep(0.04)

            logger.info(
                "Noyra feature announcement %s finished: sent=%s failed=%s recipients=%s",
                run_key,
                delivered,
                failed,
                len(recipients),
            )
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", BROADCAST_LOCK_ID)


async def feature_announcement_worker(bot: Bot) -> None:
    """Send once after deployment, then every Monday at 09:00 UTC."""
    try:
        await _send_announcement_run(bot, INITIAL_RUN_KEY)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Initial Noyra feature announcement failed")

    while True:
        now = datetime.now(timezone.utc)
        next_send = _next_monday_0900_utc(now)
        delay = max(1.0, (next_send - now).total_seconds())
        logger.info(
            "Next Noyra feature announcement scheduled for %s",
            next_send.isoformat(),
        )
        await asyncio.sleep(delay)

        run_key = f"weekly:{next_send.date().isoformat()}"
        try:
            await _send_announcement_run(bot, run_key)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled Noyra feature announcement %s failed", run_key)
            await asyncio.sleep(60)
