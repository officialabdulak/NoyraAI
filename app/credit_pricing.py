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


# Special service pricing applies only to users on the Credits Purchase Whitelist.
# Regular-user prices remain the module defaults.
_X_SERVICE_CREDITS = {
    "likes": {"regular": Decimal("2.5"), "special": Decimal("3")},
    "reposts": {"regular": 12, "special": 15},
    "bookmarks": {"regular": 4, "special": 5},
}
_X_VIEWS_CREDITS_PER_1000 = {
    "quick": {"regular": 15, "special": 20},
    "slow": {"regular": 10, "special": 15},
}


async def x_service_credits_per_unit(telegram_id: int, service: str, *, conn=None) -> int | Decimal:
    key = str(service or "").strip().lower()
    if key not in _X_SERVICE_CREDITS:
        raise ValueError("Unknown X service.")
    special = await is_credit_purchase_whitelisted(int(telegram_id), conn=conn)
    from . import secure_config
    tier = "special" if special else "regular"
    rate = Decimal(await secure_config.get_x_boost_rate(f"{key}_{tier}"))
    return rate if rate % 1 else int(rate)


async def x_service_rate(telegram_id: int, service: str, *, conn=None) -> Decimal:
    key = str(service or "").strip().lower()
    if key not in _X_SERVICE_CREDITS:
        raise ValueError("Unknown X service.")
    special = await is_credit_purchase_whitelisted(int(telegram_id), conn=conn)
    from . import secure_config
    tier = "special" if special else "regular"
    return Decimal(await secure_config.get_x_boost_rate(f"{key}_{tier}"))


async def x_service_total_credits(telegram_id: int, service: str, quantity: int, *, conn=None) -> int:
    from decimal import ROUND_CEILING

    amount = Decimal(int(quantity)) * await x_service_rate(telegram_id, service, conn=conn)
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


async def x_views_credits_per_1000(telegram_id: int, delivery: str, *, conn=None) -> int:
    key = str(delivery or "").strip().lower()
    if key not in _X_VIEWS_CREDITS_PER_1000:
        raise ValueError("Unknown X Views delivery type.")
    special = await is_credit_purchase_whitelisted(int(telegram_id), conn=conn)
    from . import secure_config
    tier = "special" if special else "regular"
    return int(Decimal(await secure_config.get_x_boost_rate(f"views_{key}_{tier}")))
