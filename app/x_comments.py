from __future__ import annotations

import json
import uuid

from . import repository
from .db import pool

RANDOM_SERVICE_ID = 6880
CUSTOM_SERVICE_ID = 6881
RANDOM_MIN = 20
CUSTOM_MIN = 10
COMMENTS_MAX = 1000
RANDOM_CREDITS_PER_COMMENT = 25
CUSTOM_CREDITS_PER_COMMENT = 30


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
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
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


def unit_price(comment_type: str) -> int:
    return CUSTOM_CREDITS_PER_COMMENT if comment_type == "custom" else RANDOM_CREDITS_PER_COMMENT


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
    credits = quantity * unit_price(kind)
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
            if not order or order["status"] == "refunded" or order["status"] not in {"failed","rejected","cancelled"}:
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
