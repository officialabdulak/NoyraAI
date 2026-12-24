from __future__ import annotations

import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import get_settings
from .db import pool

logger = logging.getLogger(__name__)
router = Router(name="feature_vote")
_broadcast_lock = asyncio.Lock()

SERVICES = (
    ("views", "𝕏 Views"),
    ("likes", "𝕏 Likes"),
    ("reposts", "𝕏 Reposts"),
    ("bookmarks", "𝕏 Bookmarks"),
)
SERVICE_BY_KEY = {key: label for key, label in SERVICES}
THANK_YOU_TEXT = (
    "<b>Thank you for your feedback!</b>\n\n"
    "Your answers help us improve Noyra AI's X services."
)


def _question_text(service_key: str) -> str:
    service = SERVICE_BY_KEY[service_key]
    return (
        f"<b>Quick service feedback</b>\n\n"
        f"Have you experienced drops with our <b>{service}</b> service?"
    )


def _feedback_keyboard(step: int) -> InlineKeyboardMarkup:
    service_key = SERVICES[step][0]
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Yes", style="danger", callback_data=f"service_feedback:{service_key}:yes"),
        InlineKeyboardButton(text="No", style="success", callback_data=f"service_feedback:{service_key}:no"),
    ]])


def _post_feedback_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="My Dashboard", style="success", callback_data="user_dashboard:open"),
        InlineKeyboardButton(text="My Persona", style="success", callback_data="user_persona:open"),
    ]])


async def ensure_schema() -> None:
    # Keep the legacy vote tables intact for historical audit data. The new survey
    # uses one session row and one answer per service so users can answer all four.
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_service_feedback_sessions (
            telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            current_step SMALLINT NOT NULL DEFAULT 0 CHECK (current_step BETWEEN 0 AND 4),
            display_name TEXT,
            username TEXT,
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            prompt_claimed_at TIMESTAMPTZ,
            prompt_sent_at TIMESTAMPTZ,
            prompt_attempts INTEGER NOT NULL DEFAULT 0,
            prompt_last_error TEXT,
            completed_at TIMESTAMPTZ,
            thank_you_claimed_at TIMESTAMPTZ,
            thank_you_sent_at TIMESTAMPTZ,
            thank_you_attempts INTEGER NOT NULL DEFAULT 0,
            thank_you_last_error TEXT
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_service_feedback_answers (
            telegram_id BIGINT NOT NULL REFERENCES noyra_service_feedback_sessions(telegram_id) ON DELETE CASCADE,
            service TEXT NOT NULL CHECK (service IN ('views','likes','reposts','bookmarks')),
            answer TEXT NOT NULL CHECK (answer IN ('yes','no')),
            answered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (telegram_id, service)
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_service_feedback_admin_alerts (
            telegram_id BIGINT NOT NULL,
            service TEXT NOT NULL,
            admin_id BIGINT NOT NULL,
            sent_at TIMESTAMPTZ,
            claimed_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (telegram_id, service, admin_id),
            FOREIGN KEY (telegram_id, service)
                REFERENCES noyra_service_feedback_answers(telegram_id, service) ON DELETE CASCADE
        )
    """)
    await pool().execute("""
        ALTER TABLE noyra_service_feedback_admin_alerts
        ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_noyra_service_feedback_pending_prompts
        ON noyra_service_feedback_sessions(current_step, updated_at)
        WHERE completed_at IS NULL AND prompt_sent_at IS NULL
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_noyra_service_feedback_pending_admin_alerts
        ON noyra_service_feedback_admin_alerts(updated_at)
        WHERE sent_at IS NULL
    """)


async def _claim_prompt(telegram_id: int) -> dict | None:
    row = await pool().fetchrow(
        """
        UPDATE noyra_service_feedback_sessions
        SET prompt_claimed_at=NOW(), prompt_attempts=prompt_attempts+1, updated_at=NOW()
        WHERE telegram_id=$1 AND current_step BETWEEN 0 AND 3
          AND completed_at IS NULL AND prompt_sent_at IS NULL
          AND (prompt_claimed_at IS NULL OR prompt_claimed_at<=NOW()-INTERVAL '1 minute')
        RETURNING current_step
        """,
        int(telegram_id),
    )
    return dict(row) if row else None


async def _send_pending_prompt(active_bot, telegram_id: int) -> bool:
    claimed = await _claim_prompt(telegram_id)
    if not claimed:
        return False
    step = int(claimed["current_step"])
    service_key = SERVICES[step][0]
    try:
        await active_bot.send_message(
            int(telegram_id),
            _question_text(service_key),
            parse_mode="HTML",
            reply_markup=_feedback_keyboard(step),
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await pool().execute(
            """
            UPDATE noyra_service_feedback_sessions
            SET prompt_claimed_at=NULL, prompt_last_error=$2, updated_at=NOW()
            WHERE telegram_id=$1 AND current_step=$3 AND prompt_sent_at IS NULL
            """,
            int(telegram_id), str(exc)[:500], step,
        )
        return False
    await pool().execute(
        """
        UPDATE noyra_service_feedback_sessions
        SET prompt_sent_at=NOW(), prompt_claimed_at=NULL, prompt_last_error=NULL, updated_at=NOW()
        WHERE telegram_id=$1 AND current_step=$2 AND prompt_sent_at IS NULL
        """,
        int(telegram_id), step,
    )
    return True


async def _send_pending_thank_you(active_bot, telegram_id: int) -> bool:
    claim = await pool().fetchrow(
        """
        UPDATE noyra_service_feedback_sessions
        SET thank_you_claimed_at=NOW(), thank_you_attempts=thank_you_attempts+1, updated_at=NOW()
        WHERE telegram_id=$1 AND current_step=4 AND completed_at IS NOT NULL
          AND thank_you_sent_at IS NULL
          AND (thank_you_claimed_at IS NULL OR thank_you_claimed_at<=NOW()-INTERVAL '1 minute')
        RETURNING telegram_id
        """,
        int(telegram_id),
    )
    if not claim:
        return False
    try:
        await active_bot.send_message(
            int(telegram_id), THANK_YOU_TEXT, parse_mode="HTML",
            reply_markup=_post_feedback_keyboard(), disable_web_page_preview=True,
        )
    except Exception as exc:
        await pool().execute(
            """
            UPDATE noyra_service_feedback_sessions
            SET thank_you_claimed_at=NULL, thank_you_last_error=$2, updated_at=NOW()
            WHERE telegram_id=$1 AND thank_you_sent_at IS NULL
            """,
            int(telegram_id), str(exc)[:500],
        )
        return False
    await pool().execute(
        """
        UPDATE noyra_service_feedback_sessions
        SET thank_you_sent_at=NOW(), thank_you_claimed_at=NULL,
            thank_you_last_error=NULL, updated_at=NOW()
        WHERE telegram_id=$1 AND thank_you_sent_at IS NULL
        """,
        int(telegram_id),
    )
    return True


async def broadcast_feedback(active_bot, *, resend: bool = False) -> dict[str, int]:
    """Start the survey for active users who have not started it yet."""
    async with _broadcast_lock:
        rows = await pool().fetch(
            """
            SELECT ua.telegram_id
            FROM user_accounts ua
            LEFT JOIN noyra_service_feedback_sessions s ON s.telegram_id=ua.telegram_id
            WHERE LOWER(COALESCE(ua.account_status,'active'))='active'
              AND s.telegram_id IS NULL
            ORDER BY ua.telegram_id
            """
        )
        started = failed = 0
        for row in rows:
            telegram_id = int(row["telegram_id"])
            await pool().execute(
                """
                INSERT INTO noyra_service_feedback_sessions(telegram_id)
                VALUES($1) ON CONFLICT(telegram_id) DO NOTHING
                """,
                telegram_id,
            )
            if await _send_pending_prompt(active_bot, telegram_id):
                started += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)

        totals = await pool().fetchrow(
            """
            SELECT
              (SELECT COUNT(*) FROM user_accounts WHERE LOWER(COALESCE(account_status,'active'))='active') AS registered,
              (SELECT COUNT(*) FROM noyra_service_feedback_sessions) AS started,
              (SELECT COUNT(*) FROM noyra_service_feedback_sessions WHERE completed_at IS NOT NULL) AS completed
            """
        )
        return {
            "sent": started,
            "failed": failed,
            "skipped": int(totals["started"]) - len(rows),
            "registered": int(totals["registered"]),
            "completed": int(totals["completed"]),
        }


async def _deliver_pending_prompts(active_bot) -> int:
    rows = await pool().fetch(
        """
        SELECT telegram_id FROM noyra_service_feedback_sessions
        WHERE current_step BETWEEN 0 AND 3 AND completed_at IS NULL
          AND prompt_sent_at IS NULL
          AND (prompt_claimed_at IS NULL OR prompt_claimed_at<=NOW()-INTERVAL '1 minute')
        ORDER BY updated_at LIMIT 100
        """
    )
    delivered = 0
    for row in rows:
        if await _send_pending_prompt(active_bot, int(row["telegram_id"])):
            delivered += 1
    completed_rows = await pool().fetch(
        """
        SELECT telegram_id FROM noyra_service_feedback_sessions
        WHERE current_step=4 AND completed_at IS NOT NULL AND thank_you_sent_at IS NULL
          AND (thank_you_claimed_at IS NULL OR thank_you_claimed_at<=NOW()-INTERVAL '1 minute')
        ORDER BY updated_at LIMIT 100
        """
    )
    for row in completed_rows:
        if await _send_pending_thank_you(active_bot, int(row["telegram_id"])):
            delivered += 1
    return delivered


async def _deliver_admin_feedback_alerts(active_bot) -> int:
    pending = await pool().fetch(
        """
        SELECT a.telegram_id,a.admin_id,a.service,v.answer,s.display_name,s.username
        FROM noyra_service_feedback_admin_alerts a
        JOIN noyra_service_feedback_answers v
          ON v.telegram_id=a.telegram_id AND v.service=a.service
        JOIN noyra_service_feedback_sessions s ON s.telegram_id=a.telegram_id
        WHERE a.sent_at IS NULL
          AND (a.claimed_at IS NULL OR a.claimed_at<=NOW()-INTERVAL '1 minute')
        ORDER BY a.updated_at LIMIT 100
        """
    )
    delivered = 0
    for row in pending:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchrow(
            """
            UPDATE noyra_service_feedback_admin_alerts
            SET claimed_at=NOW(),attempts=attempts+1,updated_at=NOW()
            WHERE telegram_id=$1 AND service=$2 AND admin_id=$3 AND sent_at IS NULL
              AND (claimed_at IS NULL OR claimed_at<=NOW()-INTERVAL '1 minute')
            RETURNING telegram_id
            """,
            telegram_id, str(row["service"]), int(row["admin_id"]),
        )
        if not claimed:
            continue
        username = str(row["username"] or "").strip().lstrip("@")
        display_name = str(row["display_name"] or "Telegram user").strip()
        user_label = (
            f'<a href="tg://user?id={telegram_id}">@{html.escape(username)}</a>'
            if username else
            f'<a href="tg://user?id={telegram_id}">{html.escape(display_name)}</a>'
        )
        service = SERVICE_BY_KEY[str(row["service"])]
        alert = (
            f"<b>X Service Feedback Received</b>\n\n"
            f"<b>Service:</b> {html.escape(service)}\n"
            f"<b>Experienced drops:</b> {str(row['answer']).upper()}\n\n"
            f"User: {user_label}\n"
            f"Name: {html.escape(display_name)} · User ID: <code>{telegram_id}</code>"
        )
        try:
            await active_bot.send_message(int(row["admin_id"]), alert, parse_mode="HTML")
        except Exception as exc:
            await pool().execute(
                """
                UPDATE noyra_service_feedback_admin_alerts
                SET claimed_at=NULL,last_error=$3,updated_at=NOW()
                WHERE telegram_id=$1 AND service=$2 AND admin_id=$4 AND sent_at IS NULL
                """,
                telegram_id, str(row["service"]), str(exc)[:500], int(row["admin_id"]),
            )
        else:
            await pool().execute(
                """
                UPDATE noyra_service_feedback_admin_alerts
                SET sent_at=NOW(),claimed_at=NULL,last_error=NULL,updated_at=NOW()
                WHERE telegram_id=$1 AND service=$2 AND admin_id=$3 AND sent_at IS NULL
                """,
                telegram_id, str(row["service"]), int(row["admin_id"]),
            )
            delivered += 1
    return delivered


async def vote_broadcast_worker(active_bot) -> None:
    """Broadcast service feedback and retry unsent prompts/admin notifications."""
    logger.info("X service feedback broadcast worker started")
    while True:
        try:
            result = await broadcast_feedback(active_bot)
            prompts = await _deliver_pending_prompts(active_bot)
            alerts = await _deliver_admin_feedback_alerts(active_bot)
            if result["sent"] or result["failed"] or prompts or alerts:
                logger.info(
                    "X service feedback: started=%s failed=%s prompt_retries=%s admin_alerts=%s",
                    result["sent"], result["failed"], prompts, alerts,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("X service feedback broadcast pass failed")
        await asyncio.sleep(30)


@router.callback_query(F.data.startswith("service_feedback:"))
async def cast_service_feedback(call: CallbackQuery) -> None:
    parts = str(call.data or "").split(":")
    if len(parts) != 3 or parts[1] not in SERVICE_BY_KEY or parts[2] not in {"yes", "no"}:
        await call.answer("This feedback option is no longer valid.", show_alert=True)
        return
    service_key, answer = parts[1], parts[2]
    step = next((i for i, (key, _) in enumerate(SERVICES) if key == service_key), -1)
    user = call.from_user
    display_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()

    async with pool().acquire() as conn:
        async with conn.transaction():
            advanced = await conn.fetchrow(
                """
                UPDATE noyra_service_feedback_sessions
                SET current_step=$2, prompt_sent_at=NULL, prompt_claimed_at=NULL,
                    updated_at=NOW(),
                    completed_at=CASE WHEN $2::SMALLINT=4::SMALLINT THEN NOW() ELSE NULL END,
                    thank_you_sent_at=NULL, thank_you_claimed_at=NULL
                WHERE telegram_id=$1 AND current_step=$3 AND completed_at IS NULL
                RETURNING telegram_id
                """,
                int(user.id), step + 1, step,
            )
            if not advanced:
                await call.answer("This question was already answered or has expired.", show_alert=True)
                return
            await conn.execute(
                """
                INSERT INTO noyra_service_feedback_answers(telegram_id,service,answer)
                VALUES($1,$2,$3)
                ON CONFLICT(telegram_id,service) DO NOTHING
                """,
                int(user.id), service_key, answer,
            )
            for admin_id in get_settings().super_admin_ids:
                await conn.execute(
                    """
                    INSERT INTO noyra_service_feedback_admin_alerts(telegram_id,service,admin_id)
                    VALUES($1,$2,$3) ON CONFLICT(telegram_id,service,admin_id) DO NOTHING
                    """,
                    int(user.id), service_key, int(admin_id),
                )
            await conn.execute(
                """
                UPDATE noyra_service_feedback_sessions
                SET display_name=COALESCE(NULLIF($2,''),display_name),
                    username=COALESCE($3,username), updated_at=NOW()
                WHERE telegram_id=$1
                """,
                int(user.id), display_name, user.username,
            )

    try:
        await call.message.delete()
    except Exception:
        logger.info("Could not delete answered feedback message for Telegram user %s", user.id)

    await call.answer("Your answer has been recorded.")
    try:
        await _deliver_admin_feedback_alerts(call.bot)
    except Exception:
        logger.exception("Could not immediately deliver X service feedback alerts for user %s", user.id)

    if step + 1 < len(SERVICES):
        try:
            await _send_pending_prompt(call.bot, int(user.id))
        except Exception:
            logger.exception("Could not send next X service feedback question to user %s", user.id)
    else:
        try:
            await _send_pending_thank_you(call.bot, int(user.id))
        except Exception:
            logger.exception("Could not send X service feedback thank-you to user %s", user.id)


@router.message(Command("sendvote"))
async def send_feature_vote_command(message: Message) -> None:
    telegram_id = int(message.from_user.id)
    is_super_admin = telegram_id in get_settings().super_admin_ids
    if not is_super_admin:
        is_super_admin = await pool().fetchval(
            "SELECT EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='super_admin')",
            telegram_id,
        )
    if not is_super_admin:
        await message.answer("This command is available to Super Admins only.")
        return

    status = await message.answer("Preparing the X service feedback broadcast…")
    result = await broadcast_feedback(message.bot, resend=True)
    await status.edit_text(
        "X service feedback broadcast completed.\n\n"
        f"Started: {result['sent']:,}\n"
        f"Failed: {result['failed']:,}\n"
        f"Already started: {result['skipped']:,}\n"
        f"Completed: {result['completed']:,}"
    )
