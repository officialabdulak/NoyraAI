from __future__ import annotations

from decimal import Decimal

from .db import pool


WHITELIST_NGN_PER_CREDIT = Decimal("1")
WHITELIST_USD_PER_CREDIT = Decimal("0.00075")


async def is_credit_purchase_whitelisted(telegram_id: int, *, conn=None) -> bool:
    query = "SELECT EXISTS(SELECT 1 FROM credit_purchase_whitelist WHERE telegram_id=$1)"
    if conn is not None:
        return bool(await conn.fetchval(query, int(telegram_id)))
    return bool(await pool().fetchval(query, int(telegram_id)))


async def is_credit_purchase_bonus_campaign_active(*, conn=None) -> bool:
    query = """SELECT EXISTS(
        SELECT 1 FROM bot_settings
        WHERE key='credit_purchase_bonus_50_started_at'
          AND NOW() < value::timestamptz + INTERVAL '72 hours'
    )"""
    if conn is not None:
        return bool(await conn.fetchval(query))
    return bool(await pool().fetchval(query))


async def credit_purchase_usd_per_credit(telegram_id: int) -> Decimal | None:
    if await is_credit_purchase_bonus_campaign_active():
        return None
    if await is_credit_purchase_whitelisted(telegram_id):
        return WHITELIST_USD_PER_CREDIT
    return None


async def credit_purchase_ngn_per_credit(telegram_id: int) -> Decimal | None:
    if await is_credit_purchase_bonus_campaign_active():
        return None
    if await is_credit_purchase_whitelisted(telegram_id):
        return WHITELIST_NGN_PER_CREDIT
    return None
