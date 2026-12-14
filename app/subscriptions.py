from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .db import pool
from .config import get_settings

SCHEMA = """
ALTER TABLE payment_intents ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'credits';
ALTER TABLE payment_intents ADD COLUMN IF NOT EXISTS plan_id TEXT;

ALTER TABLE daily_credit_allowances DROP CONSTRAINT IF EXISTS daily_credit_allowances_remaining_check;
ALTER TABLE daily_credit_allowances ADD CONSTRAINT daily_credit_allowances_remaining_check CHECK (remaining BETWEEN 0 AND 1000);

CREATE TABLE IF NOT EXISTS subscription_plans (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    duration_days INTEGER NOT NULL CHECK (duration_days > 0),
    price_usd NUMERIC(12,2) NOT NULL CHECK (price_usd >= 0),
    daily_allowance BIGINT NOT NULL DEFAULT 1000 CHECK (daily_allowance >= 0),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    is_custom BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO subscription_plans(id,name,duration_days,price_usd,daily_allowance)
VALUES ('3m','3 Months',90,5,1000),('6m','6 Months',180,10,1000),('1y','1 Year',365,15,1000),
       ('standard_1m','1 Month',30,3,500),('standard_3m','3 Months',90,7,500),('standard_6m','6 Months',180,12,500)
ON CONFLICT(id) DO NOTHING;

CREATE TABLE IF NOT EXISTS user_subscriptions (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    plan_id TEXT REFERENCES subscription_plans(id) ON DELETE SET NULL,
    plan_name TEXT NOT NULL,
    duration_days INTEGER NOT NULL,
    price_usd NUMERIC(12,2) NOT NULL DEFAULT 0,
    daily_allowance BIGINT NOT NULL DEFAULT 1000,
    starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','expired','cancelled')),
    activated_by BIGINT,
    payment_id BIGINT REFERENCES payments(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_user_subscriptions_user_expiry
ON user_subscriptions(telegram_id,expires_at DESC);

-- Public subscription plans move to 400 credits. Existing active subscribers keep
-- their current allowance until the next UTC rollover.
ALTER TABLE user_subscriptions ADD COLUMN IF NOT EXISTS pending_daily_allowance BIGINT;
ALTER TABLE user_subscriptions ADD COLUMN IF NOT EXISTS pending_daily_allowance_date DATE;
UPDATE subscription_plans SET daily_allowance=400
WHERE id IN ('3m','6m','1y','standard_1m','standard_3m','standard_6m');
UPDATE user_subscriptions
SET pending_daily_allowance=400,
    pending_daily_allowance_date=(NOW() AT TIME ZONE 'UTC')::date + 1
WHERE status='active' AND expires_at>NOW()
  AND daily_allowance=500
  AND pending_daily_allowance IS NULL;

CREATE TABLE IF NOT EXISTS subscription_whitelist (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS subscription_whitelist_migrations (
    migration_key TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
WITH first_run AS (
    INSERT INTO subscription_whitelist_migrations(migration_key)
    VALUES ('reset_all_whitelists_2026_11')
    ON CONFLICT DO NOTHING
    RETURNING migration_key
)
UPDATE subscription_whitelist
SET enabled=FALSE, updated_at=NOW()
WHERE EXISTS (SELECT 1 FROM first_run);

CREATE TABLE IF NOT EXISTS subscription_payment_events (
    payment_id BIGINT PRIMARY KEY REFERENCES payments(id) ON DELETE CASCADE,
    subscription_id BIGINT NOT NULL REFERENCES user_subscriptions(id) ON DELETE CASCADE,
    tx_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS active_generation_sessions (
    session_id UUID PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_active_generation_sessions_user
ON active_generation_sessions(telegram_id,started_at);

CREATE TABLE IF NOT EXISTS whitelisted_generation_events (
    reference TEXT PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ad_campaigns (
    id BIGSERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT FALSE,
    cooldown_hours INTEGER NOT NULL DEFAULT 168 CHECK (cooldown_hours >= 1),
    min_account_age_days INTEGER NOT NULL DEFAULT 0 CHECK (min_account_age_days >= 0),
    created_by BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ad_deliveries (
    campaign_id BIGINT NOT NULL REFERENCES ad_campaigns(id) ON DELETE CASCADE,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(campaign_id,telegram_id,sent_at)
);
CREATE INDEX IF NOT EXISTS ix_ad_deliveries_user_sent ON ad_deliveries(telegram_id,sent_at DESC);

CREATE TABLE IF NOT EXISTS subscription_prompt_deliveries (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    last_sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_subscription_prompt_last_sent
ON subscription_prompt_deliveries(last_sent_at);

CREATE TABLE IF NOT EXISTS naira_subscription_intents (
    id UUID PRIMARY KEY,
    telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES subscription_plans(id),
    expected_amount_ngn BIGINT NOT NULL CHECK (expected_amount_ngn > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','expired','paid','cancelled')),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    paid_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_naira_subscription_intents_match
ON naira_subscription_intents(telegram_id,expected_amount_ngn,status,created_at DESC);

CREATE TABLE IF NOT EXISTS naira_subscription_payment_events (
    transaction_reference TEXT PRIMARY KEY,
    subscription_id BIGINT NOT NULL UNIQUE REFERENCES user_subscriptions(id) ON DELETE CASCADE,
    intent_id UUID NOT NULL UNIQUE REFERENCES naira_subscription_intents(id),
    amount_ngn NUMERIC(14,2) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

async def ensure_schema() -> None:
    await pool().execute(SCHEMA)

async def is_whitelisted(telegram_id: int) -> bool:
    return bool(await pool().fetchval(
        "SELECT enabled FROM subscription_whitelist WHERE telegram_id=$1", int(telegram_id)
    ))

async def list_plans(active_only: bool = True, *, whitelisted: bool = False) -> list[dict[str, Any]]:
    # Insider access changes account privileges, not subscription pricing.
    # Every account sees the same public plans; legacy insider plans remain
    # in the database so existing subscriptions retain their recorded terms.
    conditions = ["id IN ('standard_1m','standard_3m','standard_6m')"]
    if active_only:
        conditions.append("active=TRUE")
    rows = await pool().fetch(
        "SELECT * FROM subscription_plans WHERE " + " AND ".join(conditions) + " ORDER BY duration_days,id"
    )
    return [dict(r) for r in rows]

async def get_plan(plan_id: str, *, active_only: bool = True) -> dict[str, Any] | None:
    """Look up one plan by its exact ID, including admin-only legacy plans."""
    query = "SELECT * FROM subscription_plans WHERE id=$1"
    if active_only:
        query += " AND active=TRUE"
    row = await pool().fetchrow(query, str(plan_id))
    return dict(row) if row else None


async def get_subscription(telegram_id: int) -> dict[str, Any] | None:
    await pool().execute(
        "UPDATE user_subscriptions SET status='expired' WHERE telegram_id=$1 AND status='active' AND expires_at<=NOW()",
        int(telegram_id),
    )
    row = await pool().fetchrow(
        """SELECT s.*, p.name AS current_plan_name,
                  COALESCE(w.enabled,FALSE) AS whitelisted
           FROM user_subscriptions s
           LEFT JOIN subscription_plans p ON p.id=s.plan_id
           LEFT JOIN subscription_whitelist w ON w.telegram_id=s.telegram_id
           WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()
           ORDER BY s.expires_at DESC LIMIT 1""", int(telegram_id)
    )
    if row:
        return dict(row)
    return None

async def get_access(telegram_id: int) -> dict[str, Any]:
    sub = await get_subscription(telegram_id)
    white = bool(await pool().fetchval(
        "SELECT enabled FROM subscription_whitelist WHERE telegram_id=$1", int(telegram_id)
    ))
    return {"subscription": sub, "whitelisted": white}

async def activate_subscription(
    telegram_id: int, plan_id: str | None, *, admin_id: int | None = None,
    duration_days: int | None = None, price_usd: Decimal | int | str = 0,
    payment_id: int | None = None, tx_hash: str | None = None
) -> dict[str, Any]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            if payment_id is not None:
                existing = await conn.fetchrow(
                    "SELECT subscription_id FROM subscription_payment_events WHERE payment_id=$1 FOR UPDATE",
                    int(payment_id)
                )
                if existing:
                    return dict(await conn.fetchrow(
                        "SELECT * FROM user_subscriptions WHERE id=$1", int(existing["subscription_id"])
                    ))
            plan = None
            if plan_id:
                plan = await conn.fetchrow(
                    "SELECT * FROM subscription_plans WHERE id=$1 AND active=TRUE FOR SHARE", str(plan_id)
                )
            days = int(duration_days or (plan["duration_days"] if plan else 0))
            if days < 1 or days > 3650:
                raise ValueError("Subscription duration must be between 1 and 3,650 days.")
            name = str(plan["name"] if plan else f"Custom · {days} Days")
            price = Decimal(str(plan["price_usd"] if plan else price_usd))
            allowance = int(plan["daily_allowance"] if plan else 1000)
            current = await conn.fetchrow(
                """SELECT id,expires_at,daily_allowance,
                          pending_daily_allowance,pending_daily_allowance_date
                   FROM user_subscriptions
                   WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
                   ORDER BY expires_at DESC LIMIT 1 FOR UPDATE""", int(telegram_id)
            )
            pending_allowance = None
            pending_allowance_date = None
            if current and allowance == 400:
                allowance = int(current["daily_allowance"])
                pending_allowance = current["pending_daily_allowance"]
                pending_allowance_date = current["pending_daily_allowance_date"]
                if pending_allowance is not None and pending_allowance_date <= datetime.now(timezone.utc).date():
                    allowance = int(pending_allowance)
                    pending_allowance = None
                    pending_allowance_date = None
                if allowance == 500 and pending_allowance is None:
                    pending_allowance = 400
                    pending_allowance_date = datetime.now(timezone.utc).date() + __import__("datetime").timedelta(days=1)
            starts = current["expires_at"] if current else datetime.now(timezone.utc)
            expires = starts + __import__("datetime").timedelta(days=days)
            if current:
                await conn.execute(
                    "UPDATE user_subscriptions SET status='expired' WHERE id=$1", int(current["id"])
                )
            row = await conn.fetchrow(
                """INSERT INTO user_subscriptions(
                    telegram_id,plan_id,plan_name,duration_days,price_usd,daily_allowance,
                    starts_at,expires_at,activated_by,payment_id,
                    pending_daily_allowance,pending_daily_allowance_date
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING *""",
                int(telegram_id), plan_id, name, days, price, allowance, starts, expires,
                int(admin_id) if admin_id else None, payment_id,
                pending_allowance, pending_allowance_date
            )
            if not current:
                await conn.execute(
                    """INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                       VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
                       ON CONFLICT(telegram_id) DO UPDATE SET
                         allowance_date=EXCLUDED.allowance_date,remaining=EXCLUDED.remaining,updated_at=NOW()""",
                    int(telegram_id), allowance
                )
            if payment_id is not None and tx_hash:
                await conn.execute(
                    """INSERT INTO subscription_payment_events(payment_id,subscription_id,tx_hash)
                       VALUES($1,$2,$3) ON CONFLICT DO NOTHING""",
                    int(payment_id), int(row["id"]), str(tx_hash)
                )
            return dict(row)

async def create_naira_subscription_intent(
    telegram_id: int, plan_id: str, expected_amount_ngn: int
) -> dict[str, Any]:
    allowed = {"standard_1m", "standard_3m", "standard_6m"}
    if str(plan_id) not in allowed or int(expected_amount_ngn) < 1:
        raise ValueError("That Naira subscription checkout is invalid.")
    plan = await pool().fetchrow(
        "SELECT * FROM subscription_plans WHERE id=$1 AND active=TRUE AND is_custom=FALSE",
        str(plan_id),
    )
    if not plan:
        raise ValueError("That subscription plan is no longer available.")
    intent_id = uuid.uuid4()
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """UPDATE naira_subscription_intents SET status='expired'
                   WHERE telegram_id=$1 AND status='pending'""",
                int(telegram_id),
            )
            row = await conn.fetchrow(
                """INSERT INTO naira_subscription_intents(
                     id,telegram_id,plan_id,expected_amount_ngn,expires_at
                   ) VALUES($1,$2,$3,$4,NOW()+INTERVAL '30 minutes')
                   RETURNING *""",
                intent_id, int(telegram_id), str(plan_id), int(expected_amount_ngn),
            )
    return {**dict(row), "plan_name": str(plan["name"]), "price_usd": str(plan["price_usd"]),
            "duration_days": int(plan["duration_days"]), "daily_allowance": int(plan["daily_allowance"])}


async def activate_naira_subscription_payment(
    conn, *, telegram_id: int, amount_ngn: Decimal, transaction_reference: str,
    intent_id: uuid.UUID | None = None,
) -> dict[str, Any] | None:
    """Activate a matching bank-transfer order atomically with its Volboo event."""
    previous = await conn.fetchrow(
        """SELECT s.* FROM naira_subscription_payment_events e
           JOIN user_subscriptions s ON s.id=e.subscription_id
           WHERE e.transaction_reference=$1""",
        str(transaction_reference),
    )
    if previous:
        return dict(previous)
    if amount_ngn != amount_ngn.to_integral_value():
        return None
    intent = await conn.fetchrow(
        """SELECT * FROM naira_subscription_intents
           WHERE telegram_id=$1 AND expected_amount_ngn=$2
             AND status IN ('pending','expired')
             AND created_at>NOW()-INTERVAL '7 days'
             AND ($3::uuid IS NULL OR id=$3)
           ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
        int(telegram_id), int(amount_ngn), intent_id,
    )
    if not intent:
        return None
    plan = await conn.fetchrow(
        "SELECT * FROM subscription_plans WHERE id=$1",
        str(intent["plan_id"]),
    )
    if not plan:
        raise ValueError("The paid subscription plan no longer exists. Contact support.")
    current = await conn.fetchrow(
        """SELECT id,expires_at,daily_allowance,
                  pending_daily_allowance,pending_daily_allowance_date
           FROM user_subscriptions
           WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
           ORDER BY expires_at DESC LIMIT 1 FOR UPDATE""",
        int(telegram_id),
    )
    allowance = int(plan["daily_allowance"])
    pending_allowance = None
    pending_allowance_date = None
    from datetime import timedelta
    if current and allowance == 400:
        allowance = int(current["daily_allowance"])
        pending_allowance = current["pending_daily_allowance"]
        pending_allowance_date = current["pending_daily_allowance_date"]
        if pending_allowance is not None and pending_allowance_date <= datetime.now(timezone.utc).date():
            allowance = int(pending_allowance)
            pending_allowance = None
            pending_allowance_date = None
        if allowance == 500 and pending_allowance is None:
            pending_allowance = 400
            pending_allowance_date = datetime.now(timezone.utc).date() + timedelta(days=1)
    starts = current["expires_at"] if current else datetime.now(timezone.utc)
    expires = starts + timedelta(days=int(plan["duration_days"]))
    if current:
        await conn.execute(
            "UPDATE user_subscriptions SET status='expired' WHERE id=$1",
            int(current["id"]),
        )
    subscription = await conn.fetchrow(
        """INSERT INTO user_subscriptions(
             telegram_id,plan_id,plan_name,duration_days,price_usd,daily_allowance,
             starts_at,expires_at,pending_daily_allowance,pending_daily_allowance_date
           ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING *""",
        int(telegram_id), str(plan["id"]), str(plan["name"]),
        int(plan["duration_days"]), Decimal(str(plan["price_usd"])),
        allowance, starts, expires, pending_allowance, pending_allowance_date,
    )
    await conn.execute(
        """INSERT INTO naira_subscription_payment_events(
             transaction_reference,subscription_id,intent_id,amount_ngn
           ) VALUES($1,$2,$3,$4)""",
        str(transaction_reference), int(subscription["id"]), intent["id"], amount_ngn,
    )
    await conn.execute(
        "UPDATE naira_subscription_intents SET status='paid',paid_at=NOW() WHERE id=$1",
        intent["id"],
    )
    if not current:
        await conn.execute(
            """INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
               VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 allowance_date=EXCLUDED.allowance_date,remaining=EXCLUDED.remaining,updated_at=NOW()""",
            int(telegram_id), allowance,
        )
    return dict(subscription)


async def cancel_granted_subscription(
    telegram_id: int, *, admin_id: int, allow_any: bool = False
) -> bool:
    """Cancel an Admin-granted subscription and immediately reconcile daily quota."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            if allow_any:
                result = await conn.execute(
                    """UPDATE user_subscriptions SET status='cancelled'
                       WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()""",
                    int(telegram_id),
                )
            else:
                result = await conn.execute(
                    """UPDATE user_subscriptions SET status='cancelled'
                       WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
                         AND activated_by=$2""",
                    int(telegram_id), int(admin_id),
                )
            removed = str(result).split()[-1] != "0"
            if not removed:
                return False

            role = await conn.fetchval(
                """SELECT CASE
                     WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                       OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                       OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                     THEN 'admin'
                     ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
                   END""",
                int(telegram_id),
            )
            active_subscription_allowance = await conn.fetchval(
                """SELECT CASE
                     WHEN pending_daily_allowance IS NOT NULL
                      AND pending_daily_allowance_date <= (NOW() AT TIME ZONE 'UTC')::date
                     THEN pending_daily_allowance
                     ELSE daily_allowance
                   END
                   FROM user_subscriptions
                   WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
                   ORDER BY expires_at DESC LIMIT 1""",
                int(telegram_id),
            )
            # Existing subscribers retain today's allowance; pending changes apply at UTC rollover.
            allowance = 100 if role == "admin" else (
                int(active_subscription_allowance) if active_subscription_allowance is not None else 5
            )

            await conn.execute(
                """INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                   VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                     allowance_date=EXCLUDED.allowance_date,
                     remaining=EXCLUDED.remaining,
                     updated_at=NOW()""",
                int(telegram_id), allowance,
            )
            await conn.execute(
                """UPDATE daily_credit_allowances d
                   SET remaining=GREATEST(0,$2-COALESCE((
                     SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
                     FROM credit_ledger cl
                     WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
                       AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                       AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
                   ),0)),updated_at=NOW()
                   WHERE d.telegram_id=$1
                     AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date""",
                int(telegram_id), allowance,
            )
    return True

async def set_whitelist(telegram_id: int, enabled: bool, admin_id: int) -> None:
    await pool().execute(
        """INSERT INTO subscription_whitelist(telegram_id,enabled,updated_by)
           VALUES($1,$2,$3) ON CONFLICT(telegram_id) DO UPDATE
           SET enabled=EXCLUDED.enabled,updated_by=EXCLUDED.updated_by,updated_at=NOW()""",
        int(telegram_id), bool(enabled), int(admin_id)
    )

async def set_custom_plan(plan_id: str, name: str, duration_days: int, price_usd: Decimal | int | str,
                          *, daily_allowance: int = 1000, active: bool = True) -> None:
    if not plan_id or len(plan_id) > 40 or not plan_id.replace("_", "").replace("-", "").isalnum() or duration_days < 1 or duration_days > 3650:
        raise ValueError("Invalid custom plan details.")
    if Decimal(str(price_usd)) < 0 or daily_allowance < 0:
        raise ValueError("Price and allowance cannot be negative.")
    await pool().execute(
        """INSERT INTO subscription_plans(id,name,duration_days,price_usd,daily_allowance,active,is_custom)
           VALUES($1,$2,$3,$4,$5,$6,TRUE) ON CONFLICT(id) DO UPDATE SET
           name=EXCLUDED.name,duration_days=EXCLUDED.duration_days,price_usd=EXCLUDED.price_usd,
           daily_allowance=EXCLUDED.daily_allowance,active=EXCLUDED.active,is_custom=TRUE,updated_at=NOW()""",
        plan_id.strip(), name.strip(), int(duration_days), Decimal(str(price_usd)), int(daily_allowance), bool(active)
    )

async def create_ad_campaign(title: str, message: str, admin_id: int, *, cooldown_hours: int = 168,
                             min_account_age_days: int = 0) -> int:
    if not title.strip() or not message.strip() or len(message) > 3500:
        raise ValueError("Provide a title and an ad message under 3,500 characters.")
    return int(await pool().fetchval(
        """INSERT INTO ad_campaigns(title,message,created_by,cooldown_hours,min_account_age_days)
           VALUES($1,$2,$3,$4,$5) RETURNING id""",
        title.strip(), message.strip(), int(admin_id), int(cooldown_hours), int(min_account_age_days)
    ))

async def set_ad_campaign_active(campaign_id: int, active: bool) -> bool:
    status = await pool().execute(
        "UPDATE ad_campaigns SET active=$2,updated_at=NOW() WHERE id=$1",
        int(campaign_id), bool(active)
    )
    return status.endswith("1")

async def deliver_one_ad(bot, telegram_id: int) -> bool:
    """Claim a due ad before sending; one campaign per user per cooldown window."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            campaign = await conn.fetchrow(
                """SELECT c.* FROM ad_campaigns c
                   WHERE c.active=TRUE
                     AND NOT EXISTS (
                       SELECT 1 FROM ad_deliveries d
                       WHERE d.campaign_id=c.id AND d.telegram_id=$1
                         AND d.sent_at > NOW()-(c.cooldown_hours * INTERVAL '1 hour')
                     )
                     AND EXISTS (
                       SELECT 1 FROM user_accounts u
                       WHERE u.telegram_id=$1 AND u.account_status='active' AND u.role='user'
                         AND u.created_at <= NOW()-(c.min_account_age_days * INTERVAL '1 day')
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM user_subscriptions s
                       WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM subscription_whitelist w
                       WHERE w.telegram_id=$1 AND w.enabled=TRUE
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM active_generation_sessions gs WHERE gs.telegram_id=$1
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM provider_usage_events e
                       WHERE e.telegram_id=$1 AND e.created_at > NOW()-INTERVAL '15 minutes'
                     )
                   ORDER BY random() LIMIT 1 FOR UPDATE SKIP LOCKED""", int(telegram_id)
            )
            if not campaign:
                return False
            delivery = await conn.fetchrow(
                """INSERT INTO ad_deliveries(campaign_id,telegram_id)
                   VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING campaign_id""",
                int(campaign["id"]), int(telegram_id)
            )
            if not delivery:
                return False
    try:
        await bot.send_message(int(telegram_id), str(campaign["message"]))
        return True
    except Exception:
        await pool().execute(
            "DELETE FROM ad_deliveries WHERE campaign_id=$1 AND telegram_id=$2 AND sent_at=(SELECT MAX(sent_at) FROM ad_deliveries WHERE campaign_id=$1 AND telegram_id=$2)",
            int(campaign["id"]), int(telegram_id)
        )
        return False

async def profile_details(telegram_id: int) -> dict[str, Any]:
    sub = await get_subscription(telegram_id)
    whitelist = bool(await pool().fetchval(
        "SELECT enabled FROM subscription_whitelist WHERE telegram_id=$1", int(telegram_id)
    ))
    payments = await pool().fetch(
        """SELECT p.amount,pm.token_symbol,p.tx_hash,p.created_at
           FROM payments p JOIN payment_intents i ON i.id=p.intent_id
           JOIN payment_methods pm ON pm.id=p.payment_method_id
           WHERE p.telegram_id=$1 AND COALESCE(i.purpose,'credits')='subscription'
           ORDER BY p.created_at DESC LIMIT 5""", int(telegram_id)
    )
    return {"subscription": sub, "whitelisted": whitelist, "payments": [dict(x) for x in payments]}


SUBSCRIPTION_PROMPT_COOLDOWN_HOURS = 72


def subscription_prompt_message(plans: list[dict[str, Any]]) -> str:
    lines = [
        "<b>Explore Noyra AI Subscriptions</b>",
        "",
        "You're currently using Noyra AI without an active subscription.",
        "Choose a plan that fits you and unlock more from your Noyra experience.",
        "",
        "<b>Available Plans</b>",
    ]
    for plan in plans:
        price = format(Decimal(str(plan["price_usd"])).normalize(), "f")
        lines.append(f"<b>{plan['name']}</b> • <code>${price}</code>")
    lines.extend([
        "",
        "You can check your current plan or dashboard anytime using the buttons below.",
    ])
    return "\n".join(lines)


def subscription_prompt_keyboard():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success", text="Explore Subscription Plans", callback_data="subscribe:open")],
        [
            InlineKeyboardButton(style="success", text="My Plans", callback_data="user_plans:open"),
            InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        ],
    ])


async def deliver_subscription_prompt(bot, telegram_id: int, *, force: bool = False) -> bool:
    """Send the subscription prompt to an eligible free User/Admin, at most once per 72h."""
    telegram_id = int(telegram_id)
    access = await get_access(telegram_id)
    plans = await list_plans(whitelisted=bool(access["whitelisted"]))
    if not plans:
        return False

    async with pool().acquire() as conn:
        async with conn.transaction():
            eligible = await conn.fetchval(
                """SELECT 1
                   FROM user_accounts u
                   WHERE u.telegram_id=$1
                     AND u.telegram_id <> ALL($2::bigint[])
                     AND u.account_status='active'
                     AND u.role IN ('user','admin')
                     AND (
                       u.created_at <= NOW()-INTERVAL '3 days'
                       OR (SELECT COUNT(*) FROM delivered_replies dr
                           WHERE dr.telegram_id=u.telegram_id) >= 300
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM user_subscriptions s
                       WHERE s.telegram_id=u.telegram_id
                         AND s.status='active' AND s.expires_at>NOW()
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM active_generation_sessions gs
                       WHERE gs.telegram_id=u.telegram_id
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM provider_usage_events e
                       WHERE e.telegram_id=u.telegram_id
                         AND e.created_at>NOW()-INTERVAL '15 minutes'
                     )
                   FOR UPDATE OF u""",
                telegram_id, list(get_settings().super_admin_ids),
            )
            if not eligible:
                return False
            claimed = await conn.fetchval(
                """INSERT INTO subscription_prompt_deliveries(telegram_id,last_sent_at)
                   VALUES($1,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE SET last_sent_at=NOW()
                   WHERE $2::boolean
                      OR subscription_prompt_deliveries.last_sent_at
                         <= NOW()-($3 * INTERVAL '1 hour')
                   RETURNING telegram_id""",
                telegram_id, bool(force), SUBSCRIPTION_PROMPT_COOLDOWN_HOURS,
            )
            if claimed is None:
                return False

    try:
        await bot.send_message(
            telegram_id,
            subscription_prompt_message(plans),
            parse_mode="HTML",
            reply_markup=subscription_prompt_keyboard(),
        )
        return True
    except Exception:
        await pool().execute(
            """DELETE FROM subscription_prompt_deliveries
               WHERE telegram_id=$1 AND last_sent_at >= NOW()-INTERVAL '2 minutes'""",
            telegram_id,
        )
        return False


async def send_subscription_prompt_broadcast(bot) -> dict[str, int]:
    """Manually send the same subscription prompt to every currently eligible free User/Admin."""
    recipients = await pool().fetch(
        """SELECT u.telegram_id
           FROM user_accounts u
           WHERE u.account_status='active' AND u.role IN ('user','admin')
             AND u.telegram_id <> ALL($1::bigint[])
             AND NOT EXISTS (
               SELECT 1 FROM user_subscriptions s
               WHERE s.telegram_id=u.telegram_id
                 AND s.status='active' AND s.expires_at>NOW()
             )
             AND NOT EXISTS (
               SELECT 1 FROM active_generation_sessions gs
               WHERE gs.telegram_id=u.telegram_id
             )
             AND NOT EXISTS (
               SELECT 1 FROM provider_usage_events e
               WHERE e.telegram_id=u.telegram_id
                 AND e.created_at>NOW()-INTERVAL '15 minutes'
             )
           ORDER BY u.telegram_id""",
        list(get_settings().super_admin_ids),
    )
    sent = failed = skipped = 0
    for recipient in recipients:
        delivered = await deliver_subscription_prompt(
            bot, int(recipient["telegram_id"]), force=True
        )
        if delivered:
            sent += 1
        else:
            skipped += 1
        await asyncio.sleep(0.08)
    return {"sent": sent, "failed": failed, "skipped": skipped}
