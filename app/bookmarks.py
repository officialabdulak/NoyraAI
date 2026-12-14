from __future__ import annotations

import asyncio
import json
import logging
import uuid

from . import repository
from .db import pool
from .the_owlet import TheOwletError, the_owlet_client
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)

BOOKMARKS_SERVICE_ID = 28750
BOOKMARKS_MIN = 10
BOOKMARKS_MAX = 2500
BOOKMARKS_CREDITS_PER_UNIT = 4


async def ensure_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS x_bookmarks_orders (
            id UUID PRIMARY KEY,
            telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            post_url TEXT NOT NULL,
            quantity BIGINT NOT NULL CHECK (quantity BETWEEN 10 AND 2500),
            credits BIGINT NOT NULL CHECK (credits = quantity * 4),
            provider TEXT NOT NULL DEFAULT 'the_owlet',
            provider_order_id TEXT,
            status TEXT NOT NULL DEFAULT 'submitting',
            provider_response JSONB NOT NULL DEFAULT '{}'::jsonb,
            failure_reason TEXT,
            completed_notified_at TIMESTAMPTZ,
            failure_notified_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""ALTER TABLE x_bookmarks_orders ADD COLUMN IF NOT EXISTS failure_notified_at TIMESTAMPTZ""")
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_bookmarks_orders_user_created
        ON x_bookmarks_orders(telegram_id, created_at DESC)
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_bookmarks_orders_status
        ON x_bookmarks_orders(status, updated_at)
    """)


async def reserve_order(telegram_id: int, *, order_id: str, post_url: str,
                        quantity: int, credits: int) -> dict | None:
    telegram_id, quantity, credits = int(telegram_id), int(quantity), int(credits)
    if not BOOKMARKS_MIN <= quantity <= BOOKMARKS_MAX or credits != quantity * 4:
        raise ValueError("Invalid bookmarks quantity or price.")
    order_uuid = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT id FROM x_bookmarks_orders WHERE id=$1 FOR UPDATE", order_uuid
            )
            if existing:
                return None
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
                       purchased_balance=GREATEST(0,purchased_balance-$2),
                       giftable_balance=GREATEST(0,giftable_balance-$3),
                       updated_at=NOW()
                   WHERE telegram_id=$1""",
                telegram_id, credits, giftable_used,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'X Bookmarks order',$4::jsonb)""",
                telegram_id, -credits, f"xbookmarks:{order_uuid}",
                json.dumps({"source":"x_bookmarks_order","order_id":str(order_uuid),
                            "purchased_credits_used":credits,
                            "giftable_credits_used":giftable_used}),
            )
            row = await conn.fetchrow(
                """INSERT INTO x_bookmarks_orders(id,telegram_id,post_url,quantity,credits,status)
                   VALUES($1,$2,$3,$4,$5,'submitting') RETURNING *""",
                order_uuid, telegram_id, post_url, quantity, credits,
            )
            return dict(row)


async def update_order(order_id: str, *, status: str, provider_order_id: str | None = None,
                       provider_response: dict | None = None, failure_reason: str | None = None) -> None:
    await pool().execute(
        """UPDATE x_bookmarks_orders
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
                "SELECT * FROM x_bookmarks_orders WHERE id=$1 FOR UPDATE", order_uuid
            )
            if not order or order["status"] == "refunded":
                return False
            if order["status"] not in {"failed", "rejected", "cancelled"}:
                return False
            debit = await conn.fetchrow(
                "SELECT metadata FROM credit_ledger WHERE reference=$1",
                f"xbookmarks:{order_uuid}",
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
                   VALUES($1,$2,'credit',$3,'X Bookmarks order refund',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(order["telegram_id"]), int(order["credits"]),
                f"xbookmarks-refund:{order_uuid}",
                json.dumps({"source":"x_bookmarks_refund","order_id":str(order_uuid),
                            "purchased_credits_restored":int(order["credits"]),
                            "giftable_credits_restored":giftable_used,"reason":str(reason)[:300]}),
            )
            if not inserted:
                await conn.execute(
                    "UPDATE x_bookmarks_orders SET status='refunded',updated_at=NOW() WHERE id=$1",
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
                """UPDATE x_bookmarks_orders
                   SET status='refunded',failure_reason=$2,updated_at=NOW() WHERE id=$1""",
                order_uuid, str(reason)[:500],
            )
            return True


async def mark_failure_notified(order_id: str) -> None:
    await pool().execute(
        """UPDATE x_bookmarks_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""",
        uuid.UUID(str(order_id)),
    )


async def list_orders(telegram_id: int, *, limit: int = 20) -> list[dict]:
    rows = await pool().fetch(
        """SELECT * FROM x_bookmarks_orders WHERE telegram_id=$1
           ORDER BY created_at DESC LIMIT $2""",
        int(telegram_id), max(1, min(100, int(limit))),
    )
    return [dict(row) for row in rows]


def _notification_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Orders", callback_data="xbookmarks:orders"),
    ]])


async def _notify(bot, order: dict, *, completed: bool) -> None:
    telegram_id = int(order["telegram_id"])
    quantity = int(order["quantity"])
    credits = int(order["credits"])
    order_id = str(order["id"])
    short_id = order_id[:8].upper()
    status = str(order.get("status") or "").lower()

    if completed:
        body = (
            "<b>𝕏 Bookmarks Order Completed</b>\n\n"
            "Your 𝕏 Bookmarks order has been successfully completed!\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Quantity: <b>{quantity:,} bookmarks</b>\n"
            f"Credits used: <b>{credits:,} credits</b>\n\n"
            "<b>Completed</b>\n"
            "Thank you for using Noyra!"
        )
        await bot.send_message(telegram_id, body, parse_mode="HTML", reply_markup=_notification_keyboard())
        await pool().execute(
            """UPDATE x_bookmarks_orders SET completed_notified_at=NOW()
               WHERE id=$1 AND completed_notified_at IS NULL""", uuid.UUID(order_id)
        )
        return

    refunded = status == "refunded"
    if not refunded:
        refunded = await refund_order(order_id, reason=str(order.get("failure_reason") or "Provider failed"))
    cancelled = status == "cancelled"
    title = "𝕏 Bookmarks Order Cancelled" if cancelled else "𝕏 Bookmarks Order Failed"
    intro = "Your order was cancelled by the provider." if cancelled else "Unfortunately, your bookmark order could not be completed."
    if refunded:
        body = (
            f"<b>{title}</b>\n\n{intro}\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Quantity: <b>{quantity:,} bookmarks</b>\n"
            f"Order cost: <b>{credits:,} credits</b>\n\n"
            f"<b>{credits:,} credits refunded</b>\n"
            "Your credits have been returned to your balance."
        )
    else:
        body = (
            "<b>𝕏 Bookmarks Refund Update</b>\n\n"
            "Your order failed, but we couldn't automatically confirm the refund.\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Refund amount: <b>{credits:,} credits</b>\n\n"
            "<b>Under review</b>\n"
            "Our team has been notified. Your refund is being reviewed. Please contact support if needed."
        )
    await bot.send_message(telegram_id, body, parse_mode="HTML", reply_markup=_notification_keyboard())
    await pool().execute(
        """UPDATE x_bookmarks_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""", uuid.UUID(order_id)
    )


async def bookmarks_delivery_worker(bot) -> None:
    while True:
        try:
            rows = await pool().fetch(
                """SELECT * FROM x_bookmarks_orders
                   WHERE (status IN ('processing','pending','in_progress','partial')
                          AND provider_order_id IS NOT NULL
                          AND updated_at<NOW()-INTERVAL '45 seconds')
                      OR (status IN ('failed','rejected','cancelled','refunded')
                          AND failure_notified_at IS NULL)
                      OR (status='completed' AND completed_notified_at IS NULL)
                   ORDER BY updated_at LIMIT 100"""
            )
            for raw in rows:
                order = dict(raw)
                order_id = str(order["id"])
                status = str(order["status"]).lower()
                if status in {"failed", "rejected", "cancelled", "refunded"}:
                    try:
                        await _notify(bot, order, completed=False)
                    except Exception:
                        logger.exception("[BOOKMARKS] Failed-order notification failed for %s", order_id[:8])
                    continue
                if status == "completed":
                    try:
                        await _notify(bot, order, completed=True)
                    except Exception:
                        logger.exception("[BOOKMARKS] Completion notification failed for %s", order_id[:8])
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
                        await update_order(order_id, status=normalized, provider_response=response)
                except TheOwletError:
                    logger.info("[BOOKMARKS] Provider status check unavailable for %s", order_id[:8])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[BOOKMARKS] Delivery worker cycle failed")
        await asyncio.sleep(60)
async def bookmarks_delivery_worker(bot) -> None:
    while True:
        try:
            rows = await pool().fetch(
                """SELECT * FROM x_bookmarks_orders
                   WHERE (status IN ('processing','pending','in_progress','partial','failed','rejected','cancelled')
                      AND (status IN ('failed','rejected','cancelled')
                           OR (provider_order_id IS NOT NULL AND updated_at<NOW()-INTERVAL '45 seconds')))
                      OR (status='completed' AND completed_notified_at IS NULL)
                      OR (status='refunded' AND failure_notified_at IS NULL)
                   ORDER BY updated_at LIMIT 100"""
            )
            for raw in rows:
                order = dict(raw)
                order_id = str(order["id"])
                status = str(order["status"]).lower()
                if status in {"failed","rejected","cancelled","refunded"}:
                    try:
                        await _notify(bot, order, completed=False)
                    except Exception:
                        logger.exception("[X_BOOKMARKS] Failed-order notification failed for %s", order_id[:8])
                    continue
                if status == "completed":
                    try:
                        await _notify(bot, order, completed=True)
                    except Exception:
                        logger.exception("[X_BOOKMARKS] Completion notification failed for %s", order_id[:8])
                    continue
                provider_id = str(order.get("provider_order_id") or "").strip()
                if not provider_id:
                    continue
                try:
                    response = await the_owlet_client.order_status(provider_id)
                    if not isinstance(response, dict):
                        continue
                    raw_status = str(response.get("status") or "").strip().lower().replace(" ","_").replace("-","_")
                    normalized = {"complete":"completed","success":"completed","finished":"completed",
                                  "canceled":"cancelled","in_process":"processing"}.get(raw_status, raw_status)
                    if normalized in {"completed","processing","pending","in_progress","partial","failed","rejected","cancelled"}:
                        await update_order(order_id, status=normalized, provider_response=response)
                        if normalized == "completed" and not order.get("completed_notified_at"):
                            order["status"] = "completed"
                            await _notify(bot, order, completed=True)
                        elif normalized in {"failed","rejected","cancelled"}:
                            order["status"] = normalized
                            order["failure_reason"] = f"Provider status: {normalized}"
                            await _notify(bot, order, completed=False)
                except TheOwletError:
                    logger.info("[X_BOOKMARKS] Status check unavailable for %s", order_id[:8])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[X_BOOKMARKS] Delivery worker cycle failed")
        await asyncio.sleep(60)
