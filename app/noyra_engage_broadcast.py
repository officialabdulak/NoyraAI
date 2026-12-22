from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .db import pool
from . import repository

logger = logging.getLogger(__name__)

BROADCAST_LOCK_ID = 867530914
INTERVAL = timedelta(days=3)

ANNOUNCEMENT_TEXT = (
    "<b>Noyra Engage is now open!</b>\n\n"
    "Join our engagement group to connect with the community and take part in engagement sessions.\n\n"
    "Invite your friends too. Share the group link and help grow the community!\n\n"
    "Welcome to Noyra Engage."
)

ANNOUNCEMENT_KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="Join Noyra Engage", url="https://t.me/NoyraEngage"),
    InlineKeyboardButton(text="My Dashboard", callback_data="user_dashboard:open"),
]])


async def _send_due_announcement(bot: Bot) -> None:
    db = pool()
    async with db.acquire() as conn:
        locked = await conn.fetchval("SELECT pg_try_advisory_lock($1)", BROADCAST_LOCK_ID)
        if not locked:
            return
        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS noyra_engage_broadcast_state (
                    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK(singleton),
                    next_send_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            await conn.execute(
                """
                INSERT INTO noyra_engage_broadcast_state(singleton, next_send_at)
                VALUES(TRUE, NOW())
                ON CONFLICT(singleton) DO NOTHING
                """
            )
            due_at = await conn.fetchval(
                "SELECT next_send_at FROM noyra_engage_broadcast_state WHERE singleton=TRUE"
            )
            if due_at is None:
                return
            now = await conn.fetchval("SELECT NOW()")
            if due_at > now:
                return

            run_key = f"engage:{due_at.isoformat()}"
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS noyra_engage_broadcast_deliveries (
                    run_key TEXT NOT NULL,
                    telegram_id BIGINT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sent_at TIMESTAMPTZ,
                    last_error TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(run_key, telegram_id)
                )
                """
            )
            recipients = await repository.list_broadcast_recipients()
            for telegram_id in recipients:
                await conn.execute(
                    """
                    INSERT INTO noyra_engage_broadcast_deliveries(run_key, telegram_id)
                    VALUES($1, $2) ON CONFLICT DO NOTHING
                    """,
                    run_key, int(telegram_id),
                )

            pending = await conn.fetch(
                """
                SELECT telegram_id FROM noyra_engage_broadcast_deliveries
                WHERE run_key=$1 AND status <> 'sent'
                ORDER BY telegram_id
                """,
                run_key,
            )
            sent = failed = 0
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
                        UPDATE noyra_engage_broadcast_deliveries
                        SET status='pending', last_error=$3, updated_at=NOW()
                        WHERE run_key=$1 AND telegram_id=$2
                        """,
                        run_key, telegram_id, str(exc)[:1000],
                    )
                    logger.info("Noyra Engage announcement failed for %s", telegram_id, exc_info=True)
                else:
                    sent += 1
                    await conn.execute(
                        """
                        UPDATE noyra_engage_broadcast_deliveries
                        SET status='sent', sent_at=NOW(), last_error=NULL, updated_at=NOW()
                        WHERE run_key=$1 AND telegram_id=$2
                        """,
                        run_key, telegram_id,
                    )
                await asyncio.sleep(0.05)

            # Advance only after this full pass. Failed recipients remain recorded
            # and will be retried on the next scheduled broadcast.
            await conn.execute(
                """
                UPDATE noyra_engage_broadcast_state
                SET next_send_at=NOW()+INTERVAL '3 days'
                WHERE singleton=TRUE
                """
            )
            logger.info(
                "Noyra Engage broadcast %s complete: sent=%s failed=%s recipients=%s",
                run_key, sent, failed, len(recipients),
            )
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", BROADCAST_LOCK_ID)


async def noyra_engage_broadcast_worker(bot: Bot) -> None:
    """Announce Noyra Engage immediately once, then every 72 hours."""
    logger.info("Noyra Engage broadcast worker started")
    while True:
        try:
            await _send_due_announcement(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Noyra Engage broadcast pass failed")
        await asyncio.sleep(300)
