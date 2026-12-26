from __future__ import annotations

import asyncio
import html
import json
import logging
import uuid

from . import repository
from .db import pool

logger = logging.getLogger(__name__)

RANDOM_SERVICE_ID = 6880
CUSTOM_SERVICE_ID = 6881
RANDOM_MIN = 20
CUSTOM_MIN = 10
COMMENTS_MAX = 1000
RANDOM_CREDITS_PER_COMMENT = 20
CUSTOM_CREDITS_PER_COMMENT = 25


async def ensure_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS x_comment_orders (
            id UUID PRIMARY KEY,
            telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            post_url TEXT NOT NULL,
            comment_type TEXT NOT NULL CHECK (comment_type IN ('random','custom')),
            quantity INTEGER NOT NULL CHECK (quantity BETWEEN 10 AND 1000),
            comments_text TEXT,
            credits BIGINT NOT NULL CHECK (credits > 0),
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
    await pool().execute("""ALTER TABLE x_comment_orders ADD COLUMN IF NOT EXISTS completed_notified_at TIMESTAMPTZ""")
    await pool().execute("""ALTER TABLE x_comment_orders ADD COLUMN IF NOT EXISTS failure_notified_at TIMESTAMPTZ""")
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_comment_orders_user_created
        ON x_comment_orders(telegram_id, created_at DESC)
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_x_comment_orders_status
        ON x_comment_orders(status, updated_at)
    """)


def minimum(comment_type: str) -> int:
    return CUSTOM_MIN if comment_type == "custom" else RANDOM_MIN


async def unit_price(comment_type: str) -> int:
    from . import secure_config
    key = "comments_custom" if str(comment_type).lower() == "custom" else "comments_random"
    return int(await secure_config.get_x_boost_rate(key))


def service_id(comment_type: str) -> int:
    return CUSTOM_SERVICE_ID if comment_type == "custom" else RANDOM_SERVICE_ID


async def reserve_order(telegram_id: int, *, order_id: str, post_url: str,
                        comment_type: str, comments: list[str] | None = None) -> dict | None:
    kind = str(comment_type).lower()
    if kind not in {"random", "custom"}:
        raise ValueError("Invalid comment type.")
    clean_comments = [str(line).strip() for line in (comments or []) if str(line).strip()]
    quantity = len(clean_comments) if kind == "custom" else int((comments or [0])[0])
    if not minimum(kind) <= quantity <= COMMENTS_MAX:
        raise ValueError("Comment quantity is outside the allowed range.")
    if kind == "custom" and len(clean_comments) != quantity:
        raise ValueError("Custom comment count does not match the requested quantity.")
    if kind == "random":
        clean_comments = []
    credits = quantity * await unit_price(kind)
    order_uuid = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow("SELECT id FROM x_comment_orders WHERE id=$1 FOR UPDATE", order_uuid)
            if existing:
                return None
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,0,0,0,NOW()) ON CONFLICT(telegram_id) DO NOTHING""", int(telegram_id)
            )
            await repository._reconcile_purchased_balance(conn, int(telegram_id))
            account = await conn.fetchrow(
                """SELECT balance,purchased_balance,giftable_balance FROM credit_accounts
                   WHERE telegram_id=$1 FOR UPDATE""", int(telegram_id)
            )
            if int(account["balance"] or 0) < credits or int(account["purchased_balance"] or 0) < credits:
                return None
            giftable_used = min(credits, max(0, int(account["giftable_balance"] or 0)))
            await conn.execute(
                """UPDATE credit_accounts SET balance=balance-$2,
                   giftable_balance=GREATEST(0,giftable_balance-$3),updated_at=NOW()
                   WHERE telegram_id=$1""", int(telegram_id), credits, giftable_used
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'X Comment order',$4::jsonb)""",
                int(telegram_id), -credits, f"xcomments:{order_uuid}",
                json.dumps({"source":"x_comment_order","order_id":str(order_uuid),
                            "purchased_credits_used":credits,"giftable_credits_used":giftable_used})
            )
            row = await conn.fetchrow(
                """INSERT INTO x_comment_orders
                   (id,telegram_id,post_url,comment_type,quantity,comments_text,credits,status)
                   VALUES($1,$2,$3,$4,$5,$6,$7,'submitting') RETURNING *""",
                order_uuid, int(telegram_id), post_url, kind, quantity,
                "\n".join(clean_comments) if kind == "custom" else None, credits
            )
            return dict(row)


async def update_order(order_id: str, *, status: str, provider_order_id: str | None = None,
                       provider_response: dict | None = None, failure_reason: str | None = None) -> None:
    await pool().execute(
        """UPDATE x_comment_orders SET status=$2,
           provider_order_id=COALESCE($3,provider_order_id),
           provider_response=$4::jsonb,
           failure_reason=COALESCE($5,failure_reason),updated_at=NOW() WHERE id=$1""",
        uuid.UUID(str(order_id)), status, provider_order_id,
        json.dumps(provider_response or {}), failure_reason
    )


async def refund_order(order_id: str, *, reason: str) -> bool:
    order_uuid = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM x_comment_orders WHERE id=$1 FOR UPDATE", order_uuid)
            if not order or order["status"] not in {"failed","rejected","cancelled","refunded"}:
                return False
            prior_refund = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM credit_ledger WHERE reference=$1)",
                f"xcomments-refund:{order_uuid}",
            )
            if prior_refund:
                await conn.execute(
                    "UPDATE x_comment_orders SET status='refunded',updated_at=NOW() WHERE id=$1",
                    order_uuid,
                )
                return False
            debit = await conn.fetchrow("SELECT metadata FROM credit_ledger WHERE reference=$1", f"xcomments:{order_uuid}")
            metadata = debit["metadata"] if debit else {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (TypeError, ValueError):
                    metadata = {}
            giftable_used = int((metadata or {}).get("giftable_credits_used", 0))
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'X Comment order refund',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(order["telegram_id"]), int(order["credits"]), f"xcomments-refund:{order_uuid}",
                json.dumps({"source":"x_comment_refund","order_id":str(order_uuid),
                            "purchased_credits_restored":int(order["credits"]),
                            "giftable_credits_restored":giftable_used,"reason":str(reason)[:300]})
            )
            if not inserted:
                await conn.execute("UPDATE x_comment_orders SET status='refunded',updated_at=NOW() WHERE id=$1", order_uuid)
                return True
            await conn.execute(
                """UPDATE credit_accounts SET balance=balance+$2,
                   purchased_balance=COALESCE(purchased_balance,0)+$2,
                   giftable_balance=LEAST(balance+$2,giftable_balance+$3),updated_at=NOW()
                   WHERE telegram_id=$1""", int(order["telegram_id"]), int(order["credits"]), giftable_used
            )
            await conn.execute(
                "UPDATE x_comment_orders SET status='refunded',failure_reason=$2,updated_at=NOW() WHERE id=$1",
                order_uuid, str(reason)[:500]
            )
            return True


async def list_orders(telegram_id: int, *, limit: int = 20) -> list[dict]:
    rows = await pool().fetch(
        """SELECT * FROM x_comment_orders WHERE telegram_id=$1
           ORDER BY created_at DESC LIMIT $2""", int(telegram_id), max(1,min(100,int(limit)))
    )
    return [dict(row) for row in rows]


async def mark_failure_notified(order_id: str) -> None:
    await pool().execute(
        """UPDATE x_comment_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""",
        uuid.UUID(str(order_id)),
    )


def _notification_keyboard():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Orders", callback_data="xcomment:orders"),
    ]])


async def _notify_super_admins(bot, order: dict, *, completed: bool) -> None:
    from .config import get_settings
    settings = get_settings()
    order_id = str(order.get("id") or "")
    short_id = order_id[:8].upper()
    status = str(order.get("status") or "").lower()
    reason = str(order.get("failure_reason") or "")
    cancelled = status == "cancelled" or "cancelled" in reason.lower()
    event = "Completed" if completed else ("Cancelled" if cancelled else "Refunded")
    kind = "Custom" if str(order.get("comment_type")) == "custom" else "Random"
    post_url = str(order.get("post_url") or "").strip()
    post = f'<a href="{html.escape(post_url, quote=True)}">Open 𝕏 post</a>' if post_url else "Unavailable"
    message = (
        f"<b>𝕏 {kind} Comment Order {event}</b>\n\n"
        f"<b>Customer ID:</b> <code>{int(order.get('telegram_id') or 0)}</code>\n"
        f"<b>Order ID:</b> <code>{short_id}</code>\n"
        f"<b>Provider Order:</b> <code>{html.escape(str(order.get('provider_order_id') or 'Not available'))}</code>\n"
        f"<b>Post:</b> {post}\n"
        f"<b>Quantity:</b> <code>{int(order.get('quantity') or 0):,} comments</code>\n"
        f"<b>Credits:</b> <code>{int(order.get('credits') or 0):,}</code>\n"
        f"<b>Status:</b> <code>{event}</code>"
    )
    if reason and not completed:
        message += f"\n<b>Reason:</b> <code>{html.escape(reason[:400])}</code>"
    for admin_id in sorted(settings.super_admin_ids):
        try:
            await bot.send_message(int(admin_id), message, parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            logger.exception("[X_COMMENTS] Could not send lifecycle alert to Super Admin %s", admin_id)


async def _notify(bot, order: dict, *, completed: bool) -> None:
    telegram_id = int(order["telegram_id"])
    quantity = int(order["quantity"])
    credits = int(order["credits"])
    order_id = str(order["id"])
    short_id = order_id[:8].upper()
    status = str(order.get("status") or "").lower()
    reason = str(order.get("failure_reason") or "")
    cancelled = status == "cancelled" or "cancelled" in reason.lower()
    kind = "Custom" if str(order.get("comment_type")) == "custom" else "Random"
    post_url = str(order.get("post_url") or "").strip()
    linked_service = (
        f'<a href="{html.escape(post_url, quote=True)}">𝕏 {kind} Comments</a>'
        if post_url else f"𝕏 {kind} Comments"
    )

    if completed:
        body = (
            f"<code>𝕏 {kind} Comment Order Completed</code>\n\n"
            f"Your {linked_service} order has been successfully completed!\n\n"
            f"Order ID: <code>{short_id}</code>\n"
            f"Quantity: <code>{quantity:,} comments</code>\n"
            f"Credits used: <code>{credits:,} credits</code>\n\n"
            "<code>Completed</code>\nThank you for using Noyra!"
        )
        await bot.send_message(
            telegram_id, body, parse_mode="HTML",
            reply_markup=_notification_keyboard(), disable_web_page_preview=True,
        )
        await pool().execute(
            """UPDATE x_comment_orders SET completed_notified_at=NOW()
               WHERE id=$1 AND completed_notified_at IS NULL""",
            uuid.UUID(order_id),
        )
        await _notify_super_admins(bot, order, completed=True)
        return

    title = "Cancelled" if cancelled else "Refunded"
    intro = (
        "Your order was cancelled by the provider."
        if cancelled else "Unfortunately, your comment order could not be completed."
    )
    body = (
        f"<code>𝕏 {kind} Comment Order {title}</code>\n\n"
        f"{intro}\n\n"
        f"Order ID: <code>{short_id}</code>\n"
        f"Quantity: <code>{quantity:,} comments</code>\n"
        f"Order cost: <code>{credits:,} credits</code>\n\n"
        f"<code>{credits:,} credits refunded</code>\n"
        "Your credits have been returned to your balance."
    )
    await bot.send_message(
        telegram_id, body, parse_mode="HTML",
        reply_markup=_notification_keyboard(), disable_web_page_preview=True,
    )
    await pool().execute(
        """UPDATE x_comment_orders SET failure_notified_at=NOW()
           WHERE id=$1 AND failure_notified_at IS NULL""",
        uuid.UUID(order_id),
    )
    await _notify_super_admins(bot, order, completed=False)


async def x_comments_delivery_worker(bot) -> None:
    from .rss import RssError, rss_client

    while True:
        has_work = False
        try:
            rows = await pool().fetch(
                """SELECT * FROM x_comment_orders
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
                status = str(order.get("status") or "").lower()

                if status in {"failed", "rejected", "cancelled", "refunded"}:
                    if status != "refunded":
                        await refund_order(order_id, reason=str(order.get("failure_reason") or status))
                        refreshed = await pool().fetchrow(
                            "SELECT * FROM x_comment_orders WHERE id=$1", uuid.UUID(order_id)
                        )
                        if refreshed:
                            order = dict(refreshed)
                    try:
                        await _notify(bot, order, completed=False)
                    except Exception:
                        logger.exception("[X_COMMENTS] Refund/cancellation notification failed for %s", order_id[:8])
                    continue

                if status == "completed":
                    try:
                        await _notify(bot, order, completed=True)
                    except Exception:
                        logger.exception("[X_COMMENTS] Completion notification failed for %s", order_id[:8])
                    continue

                provider_id = str(order.get("provider_order_id") or "").strip()
                if not provider_id:
                    continue
                try:
                    response = await rss_client.order_status(provider_id)
                    if not isinstance(response, dict):
                        continue
                    raw_status = str(response.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
                    normalized = {
                        "complete": "completed", "success": "completed",
                        "successful": "completed", "finished": "completed",
                        "canceled": "cancelled", "in_process": "processing",
                        "inprogress": "in_progress",
                    }.get(raw_status, raw_status)
                    if normalized not in {
                        "completed", "processing", "pending", "in_progress",
                        "partial", "failed", "rejected", "cancelled", "refunded",
                    }:
                        continue
                    await update_order(
                        order_id,
                        status=normalized,
                        provider_response=response,
                        failure_reason=(
                            f"Provider status: {normalized}"
                            if normalized in {"failed", "rejected", "cancelled", "refunded"}
                            else None
                        ),
                    )
                    if normalized in {"failed", "rejected", "cancelled", "refunded"}:
                        await refund_order(order_id, reason=f"Provider status: {normalized}")
                        refreshed = await pool().fetchrow(
                            "SELECT * FROM x_comment_orders WHERE id=$1", uuid.UUID(order_id)
                        )
                        if refreshed:
                            await _notify(bot, dict(refreshed), completed=False)
                    elif normalized == "completed":
                        refreshed = await pool().fetchrow(
                            "SELECT * FROM x_comment_orders WHERE id=$1", uuid.UUID(order_id)
                        )
                        if refreshed:
                            await _notify(bot, dict(refreshed), completed=True)
                except RssError:
                    logger.debug("[X_COMMENTS] Provider status check failed for %s", order_id[:8], exc_info=True)
                except Exception:
                    logger.exception("[X_COMMENTS] Delivery worker failed for %s", order_id[:8])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[X_COMMENTS] Delivery worker pass failed")
        await asyncio.sleep(5 if has_work else 45)
