from __future__ import annotations

import asyncio
import html
import json
import logging
import uuid
from decimal import Decimal

from . import repository
from .db import pool
from .credit_pricing import x_service_total_credits
from .order_dedup import reject_duplicate_active_order, DuplicateActiveOrderError
from .the_owlet import TheOwletError, the_owlet_client
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 300
IDLE_POLL_INTERVAL_SECONDS = 300

LIKES_SERVICE_ID = 28742
LIKES_MIN = 15
LIKES_MAX = 1500
LIKES_CREDITS_PER_UNIT = Decimal("2.5")


async def ensure_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS x_likes_orders (
            id UUID PRIMARY KEY,
            telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            post_url TEXT NOT NULL,
            quantity BIGINT NOT NULL CHECK (quantity BETWEEN 15 AND 1500),
            credits BIGINT NOT NULL CHECK (credits > 0),
            provider TEXT NOT NULL DEFAULT 'the_owlet',
            provider_order_id TEXT,
            status TEXT NOT NULL DEFAULT 'submitting',
            provider_response JSONB NOT NULL DEFAULT '{}'::jsonb,
            failure_reason TEXT,
            completed_notified_at TIMESTAMPTZ,
            failure_notified_at TIMESTAMPTZ,
            customer_message_chat_id BIGINT,
            customer_message_id BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # Remove the legacy fixed regular-price CHECK. Account-specific pricing is
    # validated transactionally in reserve_order() using the live whitelist rate.
    await pool().execute("""ALTER TABLE x_likes_orders DROP CONSTRAINT IF EXISTS x_likes_orders_check""")
    await pool().execute("""ALTER TABLE x_likes_orders DROP CONSTRAINT IF EXISTS x_likes_orders_quantity_check""")
    await pool().execute("""ALTER TABLE x_likes_orders ADD CONSTRAINT x_likes_orders_quantity_check CHECK (quantity BETWEEN 15 AND 1500)""")
    await pool().execute("""ALTER TABLE x_likes_orders DROP CONSTRAINT IF EXISTS x_likes_orders_credits_check""")
    await pool().execute("""ALTER TABLE x_likes_orders ADD CONSTRAINT x_likes_orders_credits_check CHECK (credits > 0)""")
    await pool().execute("""ALTER TABLE x_likes_orders ADD COLUMN IF NOT EXISTS failure_notified_at TIMESTAMPTZ""")
    await pool().execute("""ALTER TABLE x_likes_orders ADD COLUMN IF NOT EXISTS customer_message_chat_id BIGINT""")
    await pool().execute("""ALTER TABLE x_likes_orders ADD COLUMN IF NOT EXISTS customer_message_id BIGINT""")
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_likes_orders_user_created
        ON x_likes_orders(telegram_id, created_at DESC)
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_likes_orders_status
        ON x_likes_orders(status, updated_at)
    """)


async def reserve_order(telegram_id: int, *, order_id: str, post_url: str,
                        quantity: int, credits: int, message_chat_id: int,
                        message_id: int) -> dict | None:
    telegram_id, quantity, credits = int(telegram_id), int(quantity), int(credits)
    if not LIKES_MIN <= quantity <= LIKES_MAX or credits <= 0:
        raise ValueError("Invalid likes quantity or price.")
    order_uuid = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            expected_credits = await x_service_total_credits(telegram_id, "likes", quantity, conn=conn)
            if credits != expected_credits:
                raise ValueError("Invalid likes price for this account.")
            existing = await conn.fetchrow(
                "SELECT id FROM x_likes_orders WHERE id=$1 FOR UPDATE", order_uuid
            )
            if existing:
                return None
            await reject_duplicate_active_order(conn, service="likes", post_url=post_url)
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,0,0,0,NOW()) ON CONFLICT(telegram_id) DO NOTHING""",
                telegram_id,
            )
            await repository._reconcile_purchased_balance(conn, telegram_id)
            account = await conn.fetchrow(
                """SELECT balance,purchased_balance,giftable_balance
                   FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE""",
                telegram_id,
            )
            balance = int(account["balance"] or 0)
            paid = int(account["purchased_balance"] or 0)
            if balance < credits or paid < credits:
                return None
            giftable_used = min(credits, max(0, int(account["giftable_balance"] or 0)))
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,
                       -- The credit-ledger trigger owns purchased_balance updates.
                       giftable_balance=GREATEST(0,giftable_balance-$3),
                       updated_at=NOW()
                   WHERE telegram_id=$1""",
                telegram_id, credits, giftable_used,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'X Likes order',$4::jsonb)""",
                telegram_id, -credits, f"xlikes:{order_uuid}",
                json.dumps({"source":"x_likes_order","order_id":str(order_uuid),
                            "purchased_credits_used":credits,
                            "giftable_credits_used":giftable_used}),
            )
            row = await conn.fetchrow(
                """INSERT INTO x_likes_orders(
                       id,telegram_id,post_url,quantity,credits,status,
                       customer_message_chat_id,customer_message_id
                   ) VALUES($1,$2,$3,$4,$5,'submitting',$6,$7) RETURNING *""",
                order_uuid, telegram_id, post_url, quantity, credits,
                int(message_chat_id), int(message_id),
            )
            return dict(row)


async def update_order(order_id: str, *, status: str, provider_order_id: str | None = None,
                       provider_response: dict | None = None, failure_reason: str | None = None) -> None:
    await pool().execute(
        """UPDATE x_likes_orders
           SET status=$2,
               provider_order_id=COALESCE($3,provider_order_id),
               provider_response=$4::jsonb,
               failure_reason=COALESCE($5,failure_reason),
               updated_at=NOW()
           WHERE id=$1""",
        uuid.UUID(str(order_id)), status, provider_order_id,
        json.dumps(provider_response or {}), failure_reason,
    )


async def refund_order(order_id: str, *, reason: str) -> bool:
    order_uuid = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow(
                "SELECT * FROM x_likes_orders WHERE id=$1 FOR UPDATE", order_uuid
            )
            if not order or order["status"] == "refunded":
                return False
            if order["status"] not in {"failed", "rejected", "cancelled"}:
                return False
            debit = await conn.fetchrow(
                "SELECT metadata FROM credit_ledger WHERE reference=$1",
                f"xlikes:{order_uuid}",
            )
            metadata = debit["metadata"] if debit else {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (TypeError, ValueError):
                    metadata = {}
            giftable_used = int((metadata or {}).get("giftable_credits_used", 0))
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'X Likes order refund',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(order["telegram_id"]), int(order["credits"]),
                f"xlikes-refund:{order_uuid}",
                json.dumps({"source":"x_likes_refund","order_id":str(order_uuid),
                            "purchased_credits_restored":int(order["credits"]),
                            "giftable_credits_restored":giftable_used,"reason":str(reason)[:300]}),
            )
            if not inserted:
                await conn.execute(
                    "UPDATE x_likes_orders SET status='refunded',updated_at=NOW() WHERE id=$1",
                    order_uuid,
                )
                return True
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,
                       purchased_balance=COALESCE(purchased_balance,0)+$2,
                       giftable_balance=LEAST(balance+$2,giftable_balance+$3),
                       updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(order["telegram_id"]), int(order["credits"]), giftable_used,
            )
            await conn.execute(
                """UPDATE x_likes_orders
                   SET status='refunded',failure_reason=$2,updated_at=NOW() WHERE id=$1""",
                order_uuid, str(reason)[:500],
            )
            return True


async def mark_failure_notified(order_id: str) -> None:
    await pool().execute(
        """UPDATE x_likes_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""",
        uuid.UUID(str(order_id)),
    )


async def list_orders(telegram_id: int, *, limit: int = 20) -> list[dict]:
    rows = await pool().fetch(
        """SELECT * FROM x_likes_orders WHERE telegram_id=$1
           ORDER BY created_at DESC LIMIT $2""",
        int(telegram_id), max(1, min(10000, int(limit))),
    )
    orders = []
    for row in rows:
        order = dict(row)
        response = order.get("provider_response") or {}
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except (TypeError, ValueError):
                response = {}
        if (
            str(response.get("admin_marked_completed", "")).lower() == "true"
            or str(response.get("completion_source", "")).lower() == "user_confirmed_external_order"
        ):
            order["status"] = "completed"
        orders.append(order)
    return orders


def _notification_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Orders", callback_data="xlikes:orders"),
    ]])


async def _edit_original_order_message(bot, order: dict, body: str, *, reply_markup=None) -> bool:
    chat_id = order.get("customer_message_chat_id")
    message_id = order.get("customer_message_id")
    if not chat_id or not message_id:
        return False
    try:
        await bot.edit_message_text(
            body, chat_id=int(chat_id), message_id=int(message_id),
            parse_mode="HTML", reply_markup=reply_markup or _notification_keyboard(),
            disable_web_page_preview=True,
        )
        return True
    except Exception:
        logger.info("[%s] Could not edit original order message %s; sending fallback",
                    "LIKES", str(order.get("id", ""))[:8], exc_info=True)
        return False


async def _notify(bot, order: dict, *, completed: bool) -> None:
    telegram_id = int(order["telegram_id"])
    quantity = int(order["quantity"])
    credits = int(order["credits"])
    order_id = str(order["id"])
    short_id = order_id[:8].upper()
    status = str(order.get("status") or "").lower()
    post_url = str(order.get("post_url") or "").strip()
    linked_service = (
        f'<a href="{html.escape(post_url, quote=True)}">𝕏 Likes</a>'
        if post_url else "𝕏 Likes"
    )

    if completed:
        body = (
            "<code>𝕏 Likes Order Completed</code>\n\n"
            f"Your {linked_service} order has been successfully completed!\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Quantity: <code>{quantity:,} likes</code>\n"
            f"Credits used: <code>💳 {credits:,} credits</code>\n\n"
            "<code>Completed</code>\n"
            "Thank you for using Noyra!"
        )
        # Match X Views: original-message edits never replace standalone alerts.
        try:
            await _edit_original_order_message(bot, order, body)
        except Exception:
            logger.warning("Could not edit original order message %s", short_id, exc_info=True)
        await bot.send_message(
            telegram_id, body, parse_mode="HTML",
            reply_markup=_notification_keyboard(), disable_web_page_preview=True,
        )
        await pool().execute(
            """UPDATE x_likes_orders SET completed_notified_at=NOW()
               WHERE id=$1 AND completed_notified_at IS NULL""", uuid.UUID(order_id)
        )
        return

    refunded = status == "refunded"
    if not refunded:
        refunded = await refund_order(order_id, reason=str(order.get("failure_reason") or "Provider failed"))
    cancelled = status == "cancelled" or "cancelled" in str(order.get("failure_reason") or "").lower()
    title = "𝕏 Likes Order Cancelled" if cancelled else "𝕏 Likes Order Failed"
    intro = "Your order was cancelled by the provider." if cancelled else "Unfortunately, your like order could not be completed."
    if refunded:
        body = (
            f"<code>{title}</code>\n\n{intro}\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Quantity: <code>{quantity:,} likes</code>\n"
            f"Order cost: <code>{credits:,} credits</code>\n\n"
            f"<code>{credits:,} credits refunded</code>\n"
            "Your credits have been returned to your balance."
        )
    else:
        body = (
            "<code>𝕏 Likes Refund Update</code>\n\n"
            "Your order failed, but we couldn't automatically confirm the refund.\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Refund amount: <code>{credits:,} credits</code>\n\n"
            "<code>Under review</code>\n"
            "Our team has been notified. Your refund is being reviewed. Please contact support if needed."
        )
    # Match X Views: original-message edits never replace standalone alerts.
    try:
        await _edit_original_order_message(bot, order, body)
    except Exception:
        logger.warning("Could not edit original order message %s", short_id, exc_info=True)
    await bot.send_message(
        telegram_id, body, parse_mode="HTML",
        reply_markup=_notification_keyboard(), disable_web_page_preview=True,
    )
    await pool().execute(
        """UPDATE x_likes_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""", uuid.UUID(order_id)
    )

async def likes_delivery_worker(bot) -> None:
    while True:
        has_work = False
        try:
            rows = await pool().fetch(
                """SELECT * FROM x_likes_orders
                   WHERE (status IN ('processing','pending','in_progress','partial')
                          AND provider_order_id IS NOT NULL
                          AND updated_at<NOW()-INTERVAL '45 seconds')
                      OR (status IN ('failed','rejected','cancelled','refunded')
                          AND failure_notified_at IS NULL)
                      OR (status='completed' AND completed_notified_at IS NULL)
                   ORDER BY updated_at LIMIT 100"""
            )
            has_work = bool(rows)
            for raw in rows:
                order = dict(raw)
                order_id = str(order["id"])
                status = str(order["status"]).lower()
                if status in {"failed", "rejected", "cancelled", "refunded"}:
                    try:
                        await _notify(bot, order, completed=False)
                    except Exception:
                        logger.exception("[LIKES] Failed-order notification failed for %s", order_id[:8])
                    continue
                if status == "completed":
                    try:
                        await _notify(bot, order, completed=True)
                    except Exception:
                        logger.exception("[LIKES] Completion notification failed for %s", order_id[:8])
                    continue
                provider_id = str(order.get("provider_order_id") or "").strip()
                if not provider_id:
                    continue
                try:
                    response = await the_owlet_client.order_status(provider_id)
                    if not isinstance(response, dict):
                        continue
                    raw_status = str(response.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
                    normalized = {"complete": "completed", "success": "completed", "successful": "completed",
                                  "finished": "completed", "canceled": "cancelled", "in_process": "processing",
                                  "inprogress": "in_progress"}.get(raw_status, raw_status)
                    if normalized in {"completed", "processing", "pending", "in_progress", "partial", "failed", "rejected", "cancelled"}:
                        await update_order(
                            order_id, status=normalized, provider_response=response,
                            failure_reason=(f"Provider status: {normalized}" if normalized in {"failed", "rejected", "cancelled"} else None),
                        )
                except TheOwletError:
                    logger.info("[LIKES] Provider status check unavailable for %s", order_id[:8])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[LIKES] Delivery worker cycle failed")
            has_work = True
        await asyncio.sleep(POLL_INTERVAL_SECONDS if has_work else IDLE_POLL_INTERVAL_SECONDS)
