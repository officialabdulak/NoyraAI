from __future__ import annotations

import asyncio
import html
import logging
import json
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import get_settings
from .db import pool
from .x_views_delivery import _submit_rss_batch

logger = logging.getLogger(__name__)
router = Router(name="feature_vote")
_broadcast_lock = asyncio.Lock()

VOTE_TEXT = (
    "<b>Help shape Noyra AI!</b>\n\n"
    "Would you like us to add Likes and Followers Buying to Noyra AI?\n\n"
    "Cast your vote below. Your feedback matters!"
)
YES_TEXT = (
    "<b>Thanks for your support!</b>\n\n"
    "Your feedback helps us decide what to bring next to Noyra AI."
)
NO_TEXT = (
    "<b>Thanks for sharing your opinion!</b>\n\n"
    "Your feedback helps us make Noyra AI better."
)


def _vote_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Yes", style="success", callback_data="feature_vote:yes"),
        InlineKeyboardButton(text="No", style="danger", callback_data="feature_vote:no"),
    ]])


def _post_vote_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="My Dashboard", style="success", callback_data="user_dashboard:open"),
        InlineKeyboardButton(text="My Persona", style="success", callback_data="user_persona:open"),
    ]])

async def ensure_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_feature_votes (
            telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            vote TEXT NOT NULL CHECK (vote IN ('yes','no')),
            display_name TEXT,
            username TEXT,
            voted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_feature_vote_deliveries (
            telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            sent_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS noyra_feature_vote_admin_alerts (
            telegram_id BIGINT NOT NULL REFERENCES noyra_feature_votes(telegram_id) ON DELETE CASCADE,
            admin_id BIGINT NOT NULL,
            sent_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (telegram_id, admin_id)
        )
    """)


async def _send_vote_to_user(active_bot, telegram_id: int) -> bool:
    try:
        await active_bot.send_message(
            int(telegram_id),
            VOTE_TEXT,
            parse_mode="HTML",
            reply_markup=_vote_keyboard(),
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await pool().execute(
            """INSERT INTO noyra_feature_vote_deliveries(telegram_id,attempts,last_error,updated_at)
               VALUES($1,1,$2,NOW())
               ON CONFLICT(telegram_id) DO UPDATE
               SET attempts=noyra_feature_vote_deliveries.attempts+1,
                   last_error=EXCLUDED.last_error,updated_at=NOW()""",
            int(telegram_id), str(exc)[:500],
        )
        return False
    await pool().execute(
        """INSERT INTO noyra_feature_vote_deliveries(telegram_id,sent_at,attempts,last_error,updated_at)
           VALUES($1,NOW(),1,NULL,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET sent_at=NOW(),attempts=noyra_feature_vote_deliveries.attempts+1,
               last_error=NULL,updated_at=NOW()""",
        int(telegram_id),
    )
    return True


async def broadcast_vote(active_bot, *, resend: bool = False) -> dict[str, int]:
    """Send to registered users; manual resend still excludes anyone who voted."""
    async with _broadcast_lock:
        if resend:
            rows = await pool().fetch(
                """SELECT ua.telegram_id
                   FROM user_accounts ua
                   LEFT JOIN noyra_feature_votes v ON v.telegram_id=ua.telegram_id
                   WHERE LOWER(COALESCE(ua.account_status,'active'))='active'
                     AND v.telegram_id IS NULL
                   ORDER BY ua.telegram_id"""
            )
        else:
            rows = await pool().fetch(
                """SELECT ua.telegram_id
                   FROM user_accounts ua
                   LEFT JOIN noyra_feature_votes v ON v.telegram_id=ua.telegram_id
                   LEFT JOIN noyra_feature_vote_deliveries d ON d.telegram_id=ua.telegram_id
                   WHERE LOWER(COALESCE(ua.account_status,'active'))='active'
                     AND v.telegram_id IS NULL AND d.sent_at IS NULL
                     AND (d.telegram_id IS NULL OR d.updated_at<=NOW()-INTERVAL '1 minute')
                   ORDER BY ua.telegram_id"""
            )
        sent = failed = skipped = 0
        for row in rows:
            telegram_id = int(row["telegram_id"])
            ok = await _send_vote_to_user(active_bot, telegram_id)
            if ok:
                sent += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)
        totals = await pool().fetchrow(
            """SELECT
                 (SELECT COUNT(*) FROM user_accounts WHERE LOWER(COALESCE(account_status,'active'))='active') AS registered,
                 (SELECT COUNT(*) FROM user_accounts ua JOIN noyra_feature_votes v ON v.telegram_id=ua.telegram_id WHERE ua.account_status='active') AS voted"""
        )
        skipped = int(totals["voted"])
        return {"sent": sent, "failed": failed, "skipped": skipped, "registered": int(totals["registered"])}


async def _deliver_admin_vote_alerts(active_bot) -> int:
    pending = await pool().fetch(
        """SELECT a.telegram_id,a.admin_id,v.vote,v.display_name,v.username
           FROM noyra_feature_vote_admin_alerts a
           JOIN noyra_feature_votes v ON v.telegram_id=a.telegram_id
           WHERE a.sent_at IS NULL AND (a.attempts=0 OR a.updated_at<=NOW()-INTERVAL '1 minute')
           ORDER BY a.updated_at LIMIT 100"""
    )
    delivered = 0
    for row in pending:
        username = str(row["username"] or "").strip().lstrip("@")
        display_name = str(row["display_name"] or "Telegram user").strip()
        telegram_id = int(row["telegram_id"])
        if username:
            user_label = f'<a href="tg://user?id={telegram_id}">@{html.escape(username)}</a>'
        else:
            user_label = f'<a href="tg://user?id={telegram_id}">@{html.escape(display_name)}</a>'
        alert = (
            f"New Vote Received • Vote: {str(row['vote']).upper()}\n\n"
            f"User: {user_label}\n\n"
            f"Name: {html.escape(display_name)} • User ID: <code>{telegram_id}</code>"
        )
        try:
            await active_bot.send_message(int(row["admin_id"]), alert, parse_mode="HTML")
        except Exception as exc:
            await pool().execute(
                """UPDATE noyra_feature_vote_admin_alerts
                   SET attempts=attempts+1,last_error=$3,updated_at=NOW()
                   WHERE telegram_id=$1 AND admin_id=$2 AND sent_at IS NULL""",
                telegram_id, int(row["admin_id"]), str(exc)[:500],
            )
        else:
            await pool().execute(
                """UPDATE noyra_feature_vote_admin_alerts
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()
                   WHERE telegram_id=$1 AND admin_id=$2 AND sent_at IS NULL""",
                telegram_id, int(row["admin_id"]),
            )
            delivered += 1
    return delivered


async def vote_broadcast_worker(active_bot) -> None:
    """Automatically deliver once per user and retry failed sends/alerts after restarts."""
    logger.info("Feature vote broadcast worker started")
    while True:
        try:
            result = await broadcast_vote(active_bot, resend=False)
            alerts = await _deliver_admin_vote_alerts(active_bot)
            if result["sent"] or result["failed"] or alerts:
                logger.info(
                    "Feature vote delivery: sent=%s failed=%s voted_skipped=%s admin_alerts=%s",
                    result["sent"], result["failed"], result["skipped"], alerts,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Feature vote broadcast pass failed")
        await asyncio.sleep(30)


@router.callback_query(F.data.in_({"feature_vote:yes", "feature_vote:no"}))
async def cast_feature_vote(call: CallbackQuery) -> None:
    user = call.from_user
    vote = "yes" if call.data.endswith(":yes") else "no"
    display_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    username = user.username
    inserted = await pool().fetchrow(
        """INSERT INTO noyra_feature_votes(telegram_id,vote,display_name,username)
           VALUES($1,$2,$3,$4)
           ON CONFLICT(telegram_id) DO NOTHING
           RETURNING telegram_id""",
        int(user.id), vote, display_name or None, username,
    )
    if not inserted:
        await call.answer("You've already voted.", show_alert=True)
        return

    for admin_id in get_settings().super_admin_ids:
        await pool().execute(
            """INSERT INTO noyra_feature_vote_admin_alerts(telegram_id,admin_id)
               VALUES($1,$2) ON CONFLICT(telegram_id,admin_id) DO NOTHING""",
            int(user.id), int(admin_id),
        )

    try:
        await call.message.edit_text(
            YES_TEXT if vote == "yes" else NO_TEXT,
            parse_mode="HTML",
            reply_markup=_post_vote_keyboard(),
        )
    except Exception:
        logger.exception("Could not edit feature vote message for Telegram user %s", user.id)
    await call.answer("Your vote has been recorded.")
    try:
        await _deliver_admin_vote_alerts(call.bot)
    except Exception:
        logger.exception("Could not immediately deliver Super Admin vote alerts for user %s", user.id)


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

    status = await message.answer("Preparing the voting broadcast…")
    result = await broadcast_vote(message.bot, resend=True)
    await status.edit_text(
        "Voting broadcast completed.\n\n"
        f"Sent: {result['sent']:,}\n"
        f"Failed: {result['failed']:,}\n"
        f"Skipped (already voted): {result['skipped']:,}"
    )



@router.message(Command("xviewsrebuy_stuck"))
async def rebuy_stuck_slow_drip_orders(message: Message) -> None:
    """One-time, idempotent recovery for the remaining approved legacy Slow Drip order."""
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

    # The first two legacy orders already have accepted replacement batches.
    # Keep this recovery command scoped to the one unresolved order only.
    replacements = {
        "0b987353": 10_000,
    }
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS x_views_replacement_attempts (
            order_id UUID PRIMARY KEY REFERENCES x_views_orders(id) ON DELETE CASCADE,
            original_provider TEXT,
            original_provider_order_id TEXT,
            replacement_provider TEXT,
            replacement_provider_order_id TEXT,
            provider_response JSONB,
            status TEXT NOT NULL,
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""
        ALTER TABLE x_views_replacement_attempts
        ADD COLUMN IF NOT EXISTS recovery_retry_count INTEGER NOT NULL DEFAULT 0
    """)

    status_message = await message.answer("Preparing the remaining approved replacement order…")
    results: list[str] = []

    for short_id, expected_quantity in replacements.items():
        reservation = None
        async with pool().acquire() as conn:
            async with conn.transaction():
                order = await conn.fetchrow(
                    """SELECT id, quantity, post_url, provider, provider_order_id,
                              status, delivery_type, delivery_state
                       FROM x_views_orders
                       WHERE LEFT(REPLACE(id::text, '-', ''), 8)=$1
                       FOR UPDATE""",
                    short_id,
                )
                if not order:
                    results.append(f"{short_id}: order not found")
                    continue
                order_id = order["id"]
                if str(order["delivery_type"] or "").lower() != "slow":
                    results.append(f"{short_id}: skipped (not a Slow Drip order)")
                    continue
                if int(order["quantity"] or 0) != expected_quantity:
                    results.append(f"{short_id}: skipped (quantity mismatch)")
                    continue
                state = order["delivery_state"] or {}
                if isinstance(state, str):
                    try:
                        state = json.loads(state)
                    except Exception:
                        state = {}
                if not isinstance(state, dict):
                    state = {}
                if state.get("batches"):
                    results.append(f"{short_id}: skipped (a batch schedule now exists)")
                    continue
                if str(order["status"] or "").lower() not in {
                    "checking", "processing", "pending", "submitting", "in_progress"
                }:
                    results.append(f"{short_id}: skipped (status is {order['status']})")
                    continue
                inserted = await conn.fetchval(
                    """INSERT INTO x_views_replacement_attempts(
                           order_id, original_provider, original_provider_order_id, status
                       ) VALUES($1,$2,$3,'submitting')
                       ON CONFLICT(order_id) DO NOTHING
                       RETURNING order_id""",
                    order_id, order["provider"], order["provider_order_id"],
                )
                prior_attempt = None
                if not inserted:
                    prior_attempt = await conn.fetchrow(
                        """SELECT status,replacement_provider,replacement_provider_order_id,
                                  provider_response,error,recovery_retry_count
                           FROM x_views_replacement_attempts WHERE order_id=$1""",
                        order_id,
                    )
                    if not prior_attempt:
                        results.append(f"{short_id}: already attempted; no duplicate submission")
                        continue
                    prior_status = str(prior_attempt["status"] or "")
                    prior_error = str(prior_attempt["error"] or "")
                    retryable_rss_rejection = (
                        prior_status == "manual_review"
                        and "You have active order with this link. Please wait until order being completed." in prior_error
                        and int(prior_attempt["recovery_retry_count"] or 0) == 0
                    )
                    if (
                        prior_status == "manual_review"
                        and "name '_submit_rss_batch' is not defined" in prior_error
                    ):
                        # This exact failure occurred before the RSS request was made.
                        await conn.execute(
                            """UPDATE x_views_replacement_attempts
                               SET status='submitting',error=NULL,updated_at=NOW()
                               WHERE order_id=$1 AND status='manual_review'""",
                            order_id,
                        )
                        prior_attempt = None
                    elif retryable_rss_rejection:
                        # Permit exactly one controlled retry after the provider's
                        # active-order rejection; consume the retry before calling RSS.
                        retried = await conn.fetchval(
                            """UPDATE x_views_replacement_attempts
                               SET status='submitting',error=NULL,
                                   recovery_retry_count=recovery_retry_count+1,
                                   updated_at=NOW()
                               WHERE order_id=$1 AND status='manual_review'
                                 AND recovery_retry_count=0
                                 AND error LIKE '%' || $2 || '%'
                               RETURNING order_id""",
                            order_id,
                            "You have active order with this link. Please wait until order being completed.",
                        )
                        if not retried:
                            results.append(f"{short_id}: retry already consumed; manual review required")
                            continue
                        prior_attempt = None
                    elif prior_status != "provider_accepted" or not prior_attempt["replacement_provider_order_id"]:
                        results.append(f"{short_id}: already attempted; no duplicate submission")
                        continue
                accepted_response = prior_attempt["provider_response"] if prior_attempt else None
                if isinstance(accepted_response, str):
                    try:
                        accepted_response = json.loads(accepted_response)
                    except Exception:
                        accepted_response = {}
                if not isinstance(accepted_response, dict):
                    accepted_response = {}
                reservation = {
                    "id": str(order_id),
                    "quantity": int(order["quantity"]),
                    "post_url": str(order["post_url"] or ""),
                    "provider": str(order["provider"] or "rss").lower(),
                    "original_provider_order_id": str(order["provider_order_id"] or ""),
                    "accepted_provider": str(prior_attempt["replacement_provider"]) if prior_attempt else None,
                    "accepted_provider_order_id": str(prior_attempt["replacement_provider_order_id"]) if prior_attempt else None,
                    "accepted_response": accepted_response,
                }

        if not reservation:
            continue

        # Hold legacy Slow Drip scheduling while this approved replacement is
        # pending; the old order has no recoverable batch plan.
        await pool().execute(
            """UPDATE x_views_orders
               SET delivery_state=jsonb_set(
                   COALESCE(delivery_state,'{}'::jsonb),
                   '{replacement_pending_manual_review}','true'::jsonb,true
               ),updated_at=NOW()
               WHERE id=$1""",
            reservation["id"],
        )

        if not reservation["post_url"]:
            await pool().execute(
                """UPDATE x_views_replacement_attempts
                   SET status='manual_review',error='Missing post URL',updated_at=NOW()
                   WHERE order_id=$1""",
                reservation["id"],
            )
            results.append(f"{short_id}: manual review (missing post URL)")
            continue

        if reservation["accepted_provider_order_id"]:
            submitted = (
                reservation["accepted_provider"],
                reservation["accepted_provider_order_id"],
                reservation["accepted_response"] or {},
            )
        else:
            try:
                submitted = await _submit_rss_batch(
                    reservation["post_url"], reservation["quantity"]
                )
            except Exception as exc:
                logger.exception("Replacement submission raised for Slow Drip order %s", short_id)
                await pool().execute(
                    """UPDATE x_views_replacement_attempts
                       SET status='manual_review',error=$2,updated_at=NOW()
                       WHERE order_id=$1""",
                    reservation["id"], str(exc)[:500],
                )
                results.append(f"{short_id}: manual review (submission outcome uncertain)")
                continue

        # An accepted provider ID is reused above after a restart; never resubmit it.
        if submitted is None:
            await pool().execute(
                """UPDATE x_views_replacement_attempts
                   SET status='manual_review',
                       error='Provider returned no confirmed replacement order ID',
                       updated_at=NOW()
                   WHERE order_id=$1""",
                reservation["id"],
            )
            results.append(f"{short_id}: manual review (no confirmed provider order ID)")
            continue

        replacement_provider, replacement_provider_order_id, provider_response = submitted
        # Persist the provider acceptance before touching the customer order row.
        await pool().execute(
            """UPDATE x_views_replacement_attempts
               SET status='provider_accepted',replacement_provider=$2,
                   replacement_provider_order_id=$3,provider_response=$4::jsonb,
                   updated_at=NOW()
               WHERE order_id=$1 AND status IN ('submitting','provider_accepted')""",
            reservation["id"], replacement_provider, replacement_provider_order_id,
            json.dumps(provider_response),
        )

        now = datetime.now(timezone.utc)
        replacement_state = {
            "total_views": reservation["quantity"],
            "completed_views": 0,
            "remaining_views": 0,
            "initial_batch_quantity": reservation["quantity"],
            "batch_plan": [reservation["quantity"]],
            "remaining_batch_plan": [],
            "next_batch_number": 2,
            "replacement_of_legacy_order": True,
            "previous_provider_order_id": reservation["original_provider_order_id"],
            "batches": [{
                "number": 1,
                "quantity": reservation["quantity"],
                "provider": replacement_provider,
                "provider_order_id": replacement_provider_order_id,
                "status": "processing",
                "submitted_at": now.isoformat(),
                "replacement": True,
            }],
        }
        await pool().execute(
            """UPDATE x_views_orders
               SET delivery_state=$2::jsonb,status='processing',
                   provider=$3,provider_order_id=$4,
                   provider_response=$5::jsonb,delivery_next_batch_at=NULL,
                   updated_at=NOW()
               WHERE id=$1""",
            reservation["id"], json.dumps(replacement_state), replacement_provider,
            replacement_provider_order_id, json.dumps(provider_response),
        )
        await pool().execute(
            """UPDATE x_views_replacement_attempts
               SET status='recorded',updated_at=NOW()
               WHERE order_id=$1 AND status='provider_accepted'""",
            reservation["id"],
        )
        logger.warning(
            "[X_VIEWS] Admin replacement submitted for legacy Slow Drip order %s quantity=%s provider=%s",
            short_id, reservation["quantity"], replacement_provider,
        )
        results.append(
            f"{short_id}: replacement submitted ({reservation['quantity']:,} views)"
        )

    await status_message.edit_text(
        "<b>Slow Drip replacement results</b>\n\n"
        + "\n".join(results)
        + "\n\nOriginal provider jobs were not cancelled. Full-quantity replacements may result in extra views if an original batch already delivered.",
        parse_mode="HTML",
    )
