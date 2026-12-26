from __future__ import annotations
from .credit_pricing import x_views_credits_per_1000
from .order_dedup import reject_duplicate_active_order, DuplicateActiveOrderError



import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from .config import get_settings
from .credit_pools import allocate_reply_spend, is_purchased_credit_source



from .db import pool





def norm_username(username: str) -> str:

    return username.strip().lstrip("@").lower()





def norm_quest_code(quest_code: str | int) -> str:

    """

    Normalize imported quest identifiers to the stored format.



    Examples:

        52      -> #52

        "52"    -> #52

        "#52"   -> #52

        " #52 " -> #52

    """

    value = str(

        quest_code

    ).strip()



    if not value:

        raise ValueError(

            "Quest code cannot be empty"

        )



    clean = (

        value

        .lstrip("#")

        .strip()

    )



    if not clean:

        raise ValueError(

            "Invalid quest code"

        )



    return f"#{clean}"





async def upsert_client(data) -> None:

    await pool().execute(

        """

        INSERT INTO clients(

            client_id,

            x_user_id,

            username,

            username_norm,

            active,

            reply_bot_enabled,

            policy_json,

            updated_at

        )

        VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,NOW())



        ON CONFLICT(client_id) DO UPDATE SET

            x_user_id=EXCLUDED.x_user_id,

            username=EXCLUDED.username,

            username_norm=EXCLUDED.username_norm,

            active=EXCLUDED.active,

            reply_bot_enabled=EXCLUDED.reply_bot_enabled,

            policy_json=EXCLUDED.policy_json,

            updated_at=NOW()

        """,

        data.client_id,

        data.x_user_id,

        data.username,

        norm_username(

            data.username

        ),

        data.active,

        data.reply_bot_enabled,

        json.dumps(

            data.policy

        ),

    )





async def upsert_access_user(data) -> None:

    if data.role not in {

        "creator",

        "admin",

        "super_admin",

    }:

        raise ValueError(

            "Invalid role"

        )



    await pool().execute(

        """

        INSERT INTO access_users(

            telegram_id,

            creator_id,

            role,

            active,

            updated_at

        )

        VALUES($1,$2,$3,$4,NOW())



        ON CONFLICT(telegram_id) DO UPDATE SET

            creator_id=EXCLUDED.creator_id,

            role=EXCLUDED.role,

            active=EXCLUDED.active,

            updated_at=NOW()

        """,

        data.telegram_id,

        data.creator_id,

        data.role,

        data.active,

    )





async def save_stream_tweet(data) -> None:

    quest_code = (

        norm_quest_code(

            data.quest_code

        )

        if data.quest_code

        else None

    )



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.execute(

                """

                INSERT INTO stream_tweets(

                    tweet_id,

                    tweet_url,

                    tweet_text,

                    client_id,

                    client_x_user_id,

                    client_username,

                    quest_code,

                    created_at

                )

                VALUES($1,$2,$3,$4,$5,$6,$7,$8::timestamptz)



                ON CONFLICT(tweet_id) DO UPDATE SET

                    tweet_url=EXCLUDED.tweet_url,

                    tweet_text=EXCLUDED.tweet_text,

                    client_id=EXCLUDED.client_id,

                    client_x_user_id=EXCLUDED.client_x_user_id,

                    client_username=EXCLUDED.client_username,

                    quest_code=COALESCE(

                        EXCLUDED.quest_code,

                        stream_tweets.quest_code

                    ),

                    created_at=COALESCE(

                        EXCLUDED.created_at,

                        stream_tweets.created_at

                    ),

                    received_at=NOW()

                """,

                data.tweet_id,

                data.tweet_url,

                data.tweet_text,

                data.client_id,

                data.client_x_user_id,

                data.client_username,

                quest_code,

                data.created_at,

            )



            # Keep quest lookup separate from the one-row-per-tweet cache.

            # Multiple quest codes may legitimately point to the same

            # X tweet, so every quest gets its own durable mapping.

            if quest_code:

                await conn.execute(

                    """

                    INSERT INTO quest_tweet_mappings(

                        quest_code,

                        tweet_id,

                        created_at,

                        updated_at

                    )

                    VALUES($1,$2,NOW(),NOW())



                    ON CONFLICT(quest_code) DO UPDATE SET

                        tweet_id=EXCLUDED.tweet_id,

                        updated_at=NOW()

                    """,

                    quest_code,

                    str(

                        data.tweet_id

                    ),

                )





async def ensure_user_account(telegram_id: int):
    """Create an active beta account and award the launch X Views bonus only once."""
    inserted = await pool().fetchval(
        "INSERT INTO user_accounts(telegram_id,role,account_status) VALUES($1,'user','active') "
        "ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
        int(telegram_id),
    )
    if inserted is not None:
        await award_x_views_bonus(int(telegram_id))
    return await get_user_account(telegram_id)


async def award_x_views_bonus(telegram_id: int, *, credits: int = 20) -> bool:
    """Grant the signup X Views bonus once per user in the launch campaign."""
    inserted = await pool().fetchval(
        """INSERT INTO x_views_bonus_grants(
               campaign_id,telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at
           )
           SELECT 'launch_20261207',$1,$2,$2,NOW(),NOW()+INTERVAL '14 days'
           WHERE EXISTS(SELECT 1 FROM x_views_bonus_campaigns WHERE campaign_id='launch_20261207')
           ON CONFLICT(campaign_id,telegram_id) DO NOTHING
           RETURNING telegram_id""",
        int(telegram_id), int(credits),
    )
    return inserted is not None


async def award_x_views_bonus_to_all(extra_telegram_ids: list[int] | None = None) -> int:
    """Idempotently award launch bonus to all current accounts and Super Admins."""
    extra_ids = [int(value) for value in (extra_telegram_ids or [])]
    for telegram_id in extra_ids:
        await pool().execute(
            """INSERT INTO user_accounts(telegram_id,role,account_status)
               VALUES($1,'user','active') ON CONFLICT(telegram_id) DO NOTHING""",
            telegram_id,
        )
    rows = await pool().fetch(
        """INSERT INTO x_views_bonus_grants(
               campaign_id,telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at
           )
           SELECT 'launch_20261207',cohort.telegram_id,20,20,NOW(),NOW()+INTERVAL '14 days'
           FROM (
               SELECT telegram_id FROM user_accounts
               UNION SELECT unnest($1::bigint[])
           ) AS cohort
           ON CONFLICT(campaign_id,telegram_id) DO NOTHING
           RETURNING telegram_id""",
        extra_ids,
    )
    return len(rows)


async def get_x_views_bonus_status(telegram_id: int) -> dict | None:
    row = await pool().fetchrow(
        """SELECT COALESCE(SUM(bonus_credits),0) AS bonus_credits,
                  COALESCE(SUM(remaining_credits) FILTER (WHERE expires_at>NOW()),0) AS remaining_credits,
                  COALESCE(SUM(remaining_credits) FILTER (WHERE expires_at>NOW()),0) AS available_credits,
                  MIN(expires_at) FILTER (WHERE remaining_credits>0 AND expires_at>NOW()) AS expires_at,
                  MIN(awarded_at) AS awarded_at
           FROM x_views_bonus_grants WHERE telegram_id=$1""",
        int(telegram_id),
    )
    if not row or int(row["bonus_credits"] or 0) == 0:
        return None
    return dict(row)


async def get_x_views_bonus_settings() -> dict:
    rows = await pool().fetch(
        "SELECT key,value FROM bot_settings WHERE key IN ('x_views_bonus_credits','x_views_bonus_days','x_views_bonus_reminders')"
    )
    values = {str(row["key"]): str(row["value"]) for row in rows}
    return {
        "credits": max(1, min(10000, int(values.get("x_views_bonus_credits", "20")))),
        "days": max(1, min(90, int(values.get("x_views_bonus_days", "14")))),
        "reminders": values.get("x_views_bonus_reminders", "true").lower() in {"1","true","yes","on"},
    }


async def set_x_views_bonus_setting(key: str, value: str) -> None:
    if key not in {"x_views_bonus_credits","x_views_bonus_days","x_views_bonus_reminders"}:
        raise ValueError("Unknown X Views bonus setting")
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES($1,$2,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        key, str(value),
    )


async def create_x_views_bonus_campaign(*, campaign_id: str, name: str, credits: int,
                                        duration_days: int, awarded_by: int) -> dict:
    """Create a new 14-day-style bonus campaign and award all active accounts atomically."""
    credits, duration_days = int(credits), int(duration_days)
    async with pool().acquire() as conn:
        async with conn.transaction():
            recipients = await conn.fetch(
                """SELECT telegram_id FROM user_accounts WHERE account_status='active'
                   UNION SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'"""
            )
            await conn.execute(
                """INSERT INTO x_views_bonus_campaigns(
                       campaign_id,campaign_name,credits_per_user,duration_days,awarded_by,recipients_count
                   ) VALUES($1,$2,$3,$4,$5,$6)""",
                campaign_id, name[:120], credits, duration_days, int(awarded_by), len(recipients),
            )
            for recipient in recipients:
                await conn.execute(
                    """INSERT INTO x_views_bonus_grants(
                           campaign_id,telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at
                       ) VALUES($1,$2,$3,$3,NOW(),NOW()+($4::int * INTERVAL '1 day'))
                       ON CONFLICT(campaign_id,telegram_id) DO NOTHING""",
                    campaign_id, int(recipient["telegram_id"]), credits, duration_days,
                )
    return {"campaign_id":campaign_id,"recipients":len(recipients),
            "recipient_ids":[int(row["telegram_id"]) for row in recipients],
            "credits":credits,"days":duration_days}


async def count_x_views_bonus_recipients() -> int:
    row = await pool().fetchrow(
        """SELECT COUNT(*) AS total FROM (
               SELECT telegram_id FROM user_accounts WHERE account_status='active'
               UNION SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
           ) recipients"""
    )
    return int(row["total"] or 0)


async def list_owlet_quick_orders_for_rss_recovery(limit: int = 300, *, shard_count: int = 1, shard_index: int = 0) -> list[dict]:
    """Find Quick Drip orders stuck awaiting Owlet response with no provider ID."""
    rows = await pool().fetch(
        """SELECT id,telegram_id,post_url,quantity,credits,provider,provider_order_id,
                  status,delivery_type,completion_notified_at
           FROM x_views_orders
           WHERE COALESCE(delivery_type,'quick')='quick'
             AND provider='owlet'
             AND provider_order_id IS NULL
             AND status IN ('checking','submitting')
             AND ($2::int <= 1 OR MOD(ABS(hashtextextended(id::text, 0)), $2::int) = $3::int)
           ORDER BY created_at ASC
           LIMIT $1""",
        max(1, min(int(limit), 500)), max(1,int(shard_count)), max(0,int(shard_index)),
    )
    return [dict(row) for row in rows]


async def list_x_views_orders_needing_sync(limit: int = 100, *, shard_count: int = 1, shard_index: int = 0) -> list[dict]:
    """Return non-terminal provider orders for an explicit status refresh."""
    rows = await pool().fetch(
        """SELECT id,telegram_id,post_url,quantity,credits,provider,provider_order_id,status,delivery_type,delivery_state,completion_notified_at,order_chat_id,order_message_id
           FROM x_views_orders
           WHERE provider_order_id IS NOT NULL
             AND status IN ('submitting','pending','processing','checking','in_progress','partial','cancelled','canceled')
             AND ($2::int <= 1 OR MOD(ABS(hashtextextended(id::text, 0)), $2::int) = $3::int)
           ORDER BY updated_at ASC
           LIMIT $1""",
        max(1, min(int(limit), 500)), max(1,int(shard_count)), max(0,int(shard_index)),
    )
    return [dict(row) for row in rows]




async def list_active_slow_x_views_orders(limit: int = 100, *, shard_count: int = 1, shard_index: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """SELECT id,telegram_id,post_url,quantity,credits,status,provider,provider_order_id,
                  delivery_duration_seconds,delivery_started_at,delivery_deadline_at,
                  delivery_finish_by,delivery_next_batch_at,delivery_state,completion_notified_at,order_chat_id,order_message_id
           FROM x_views_orders
           WHERE delivery_type='slow'
             AND COALESCE(delivery_state->>'replacement_of_legacy_order','false') <> 'true'
             AND (
                 status IN ('submitting','pending','processing','checking','in_progress','partial','cancelled','canceled')
                 OR (
                     status='completed'
                     AND COALESCE((delivery_state->>'remaining_views')::bigint,0)>0
                 )
             )
             AND ($2::int <= 1 OR MOD(ABS(hashtextextended(id::text, 0)), $2::int) = $3::int)
           ORDER BY COALESCE(delivery_next_batch_at,updated_at),created_at
           LIMIT $1""",
        max(1, min(int(limit), 500)), max(1,int(shard_count)), max(0,int(shard_index)),
    )
    return [dict(row) for row in rows]


async def update_x_views_delivery_state(
    order_id: str, *, delivery_state: dict, status: str | None = None,
    provider: str | None = None, provider_order_id: str | None = None,
    provider_response: dict | None = None, next_batch_at=None,
    clear_next_batch_at: bool = False,
) -> None:
    order_id = uuid.UUID(str(order_id))
    await pool().execute(
        """UPDATE x_views_orders
           SET delivery_state=$2::jsonb,
               status=COALESCE($3,status),
               provider=COALESCE($4,provider),
               provider_order_id=COALESCE($5,provider_order_id),
               provider_response=COALESCE($6::jsonb,provider_response),
               delivery_next_batch_at=CASE WHEN $8 THEN NULL ELSE COALESCE($7,delivery_next_batch_at) END,
               completion_notified_at=CASE
                   WHEN status='completed' AND $3='processing'
                        AND COALESCE(($2::jsonb->>'remaining_views')::bigint,0)>0
                   THEN NULL ELSE completion_notified_at END,
               updated_at=NOW()
           WHERE id=$1""",
        order_id, json.dumps(delivery_state), status, provider, provider_order_id,
        json.dumps(provider_response) if provider_response is not None else None, next_batch_at,
        bool(clear_next_batch_at),
    )


async def list_x_views_orders_pending_completion(limit: int = 100, *, shard_count: int = 1, shard_index: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """SELECT id,telegram_id,post_url,quantity,credits,delivery_type,delivery_state,status,completion_notified_at,order_chat_id,order_message_id
           FROM x_views_orders
           WHERE status='completed' AND completion_notified_at IS NULL
             AND (
                 COALESCE(delivery_type,'quick') <> 'slow'
                 OR (
                     COALESCE((delivery_state->>'remaining_views')::bigint,quantity::bigint)=0
                     AND COALESCE((delivery_state->>'completed_views')::bigint,0)>=quantity
                 )
             )
             AND ($2::int <= 1 OR MOD(ABS(hashtextextended(id::text, 0)), $2::int) = $3::int)
           ORDER BY updated_at ASC LIMIT $1""",
        max(1, min(int(limit), 500)), max(1,int(shard_count)), max(0,int(shard_index)),
    )
    return [dict(row) for row in rows]


async def set_x_views_order_message_id(order_id: str, chat_id: int, message_id: int) -> None:
    await pool().execute(
        """UPDATE x_views_orders
           SET order_chat_id=$2,order_message_id=$3,updated_at=NOW()
           WHERE id=$1""",
        uuid.UUID(str(order_id)), int(chat_id), int(message_id),
    )


async def mark_x_views_completion_notified(order_id: str) -> bool:
    result = await pool().execute(
        """UPDATE x_views_orders SET completion_notified_at=NOW(),updated_at=NOW()
           WHERE id=$1 AND completion_notified_at IS NULL AND status='completed'
             AND (
                 COALESCE(delivery_type,'quick') <> 'slow'
                 OR (
                     COALESCE((delivery_state->>'remaining_views')::bigint,quantity::bigint)=0
                     AND COALESCE((delivery_state->>'completed_views')::bigint,0)>=quantity
                 )
             )""",
        uuid.UUID(str(order_id)),
    )
    return result.endswith("1")


async def get_x_views_admin_analytics(limit: int = 10, offset: int = 0) -> dict:
    """Return consistent X Views totals, separating active, completed, and refunded orders."""
    non_refunded_filter = """status NOT IN ('rejected','failed','refunded','cancelled','canceled')"""
    # Match the status page: slow-drip orders remain Processing until all
    # requested views are delivered, even if the provider batch status is completed.
    slow_incomplete_filter = """(
        delivery_type='slow'
        AND COALESCE(
            (delivery_state->>'remaining_views')::bigint,
            GREATEST(quantity::bigint-COALESCE((delivery_state->>'completed_views')::bigint,0),0)
        ) > 0
    )"""
    completed_filter = """status IN ('completed','complete','success','successful','finished') AND NOT """ + slow_incomplete_filter
    failed_filter = """status IN ('rejected','failed','refunded','cancelled','canceled')"""
    processing_filter = (
        "status IN ('submitting','pending','processing','checking','in_progress','in progress','partial','queued','awaiting') OR "
        "(status NOT IN ('rejected','failed','refunded','cancelled','canceled') AND " + slow_incomplete_filter + ")"
    )

    summary = await pool().fetchrow(
        f"""SELECT COUNT(*) FILTER (WHERE {non_refunded_filter}) AS orders,
                   COALESCE(SUM(quantity) FILTER (WHERE {non_refunded_filter}),0) AS views_ordered,
                   COALESCE(SUM(credits) FILTER (WHERE {non_refunded_filter}),0) AS credits_charged,
                   COUNT(*) FILTER (WHERE {completed_filter}) AS completed,
                   COUNT(*) FILTER (WHERE {failed_filter}) AS failed_or_refunded,
                   COUNT(*) FILTER (WHERE {processing_filter}) AS pending,
                   COUNT(DISTINCT telegram_id) FILTER (WHERE {non_refunded_filter}) AS buyers
            FROM x_views_orders"""
    )
    buyers = await pool().fetch(
        f"""SELECT o.telegram_id,COALESCE(tp.display_name,tp.username,'Unknown') AS display_name,
                   tp.username,COUNT(*) AS orders,COALESCE(SUM(o.quantity),0) AS views,
                   COALESCE(SUM(o.credits),0) AS credits,
                   MAX(o.created_at) AS last_order
            FROM x_views_orders o
            LEFT JOIN telegram_profiles tp ON tp.telegram_id=o.telegram_id
            WHERE {non_refunded_filter.replace('status', 'o.status')}
            GROUP BY o.telegram_id,tp.display_name,tp.username
            ORDER BY SUM(o.credits) DESC,MAX(o.created_at) DESC
            LIMIT $1 OFFSET $2""",
        max(1,min(int(limit),50)),max(0,int(offset)),
    )
    campaign = await pool().fetchrow(
        """SELECT COUNT(*) AS campaigns,COALESCE(SUM(recipients_count),0) AS total_awarded_users
           FROM x_views_bonus_campaigns"""
    )
    bonus = await pool().fetchrow(
        f"""WITH grant_totals AS (
                SELECT COALESCE(SUM(bonus_credits),0) AS awarded,
                       COALESCE(SUM(remaining_credits) FILTER (WHERE expires_at>NOW()),0) AS remaining,
                       COUNT(DISTINCT telegram_id) FILTER (WHERE remaining_credits>0 AND expires_at>NOW()) AS users_with_bonus
                FROM x_views_bonus_grants
            ), order_totals AS (
                SELECT COALESCE(SUM(x_views_bonus_credits_used)
                    FILTER (WHERE {non_refunded_filter}),0) AS spent
                FROM x_views_orders
            )
            SELECT g.awarded,g.remaining,g.users_with_bonus,o.spent,
                   GREATEST(g.awarded-o.spent-g.remaining,0) AS expired
            FROM grant_totals g CROSS JOIN order_totals o"""
    )
    return {"summary":dict(summary),"buyers":[dict(row) for row in buyers],
            "campaign":dict(campaign),"bonus":dict(bonus)}


async def get_x_boost_service_admin_analytics(service: str, limit: int = 5, offset: int = 0) -> dict:
    """Return order totals and top buyers for a supported X Boost service."""
    tables = {
        "likes": "x_likes_orders",
        "repost": "x_repost_orders",
        "bookmarks": "x_bookmarks_orders",
        "comments": "x_comment_orders",
    }
    table = tables.get(str(service or "").strip().lower())
    if not table:
        raise ValueError("Unsupported X Boost analytics service.")

    # A manually confirmed external completion is authoritative even if an
    # older provider/failure status was retained on the order row.
    effective_status = """CASE
        WHEN LOWER(COALESCE(provider_response->>'admin_marked_completed','false'))='true'
          OR LOWER(COALESCE(provider_response->>'completion_source',''))='user_confirmed_external_order'
        THEN 'completed'
        ELSE LOWER(BTRIM(COALESCE(status,'')))
    END"""
    non_refunded = f"{effective_status} NOT IN ('rejected','failed','refunded','cancelled','canceled')"
    completed = f"{effective_status} IN ('completed','complete','success','successful','finished')"
    failed = f"{effective_status} IN ('rejected','failed','refunded','cancelled','canceled')"
    processing = f"""{effective_status} IN ('submitting','pending','processing','checking','in_progress',
                               'in progress','partial','queued','awaiting')"""
    summary = await pool().fetchrow(
        f"""SELECT COUNT(*) FILTER (WHERE {non_refunded}) AS orders,
                   COALESCE(SUM(quantity) FILTER (WHERE {non_refunded}),0) AS quantity_ordered,
                   COALESCE(SUM(credits) FILTER (WHERE {non_refunded}),0) AS credits_charged,
                   COUNT(*) FILTER (WHERE {completed}) AS completed,
                   COUNT(*) FILTER (WHERE {failed}) AS failed_or_refunded,
                   COUNT(*) FILTER (WHERE {processing}) AS pending,
                   COUNT(DISTINCT telegram_id) FILTER (WHERE {non_refunded}) AS buyers
            FROM {table}"""
    )
    buyers = await pool().fetch(
        f"""SELECT o.telegram_id,COALESCE(tp.display_name,tp.username,'Unknown') AS display_name,
                   tp.username,COUNT(*) AS orders,COALESCE(SUM(o.quantity),0) AS quantity,
                   COALESCE(SUM(o.credits),0) AS credits,MAX(o.created_at) AS last_order
            FROM {table} o
            LEFT JOIN telegram_profiles tp ON tp.telegram_id=o.telegram_id
            WHERE {non_refunded.replace('status', 'o.status')}
            GROUP BY o.telegram_id,tp.display_name,tp.username
            ORDER BY SUM(o.credits) DESC,MAX(o.created_at) DESC
            LIMIT $1 OFFSET $2""",
        max(1, min(int(limit), 50)), max(0, int(offset)),
    )
    return {"summary": dict(summary), "buyers": [dict(row) for row in buyers]}


async def award_x_views_bonus_campaign(*, campaign_id: str, name: str, credits: int,
                                       duration_days: int, awarded_by: int) -> dict:
    return await create_x_views_bonus_campaign(
        campaign_id=campaign_id,name=name,credits=credits,duration_days=duration_days,awarded_by=awarded_by
    )


async def get_user_account(telegram_id: int):
    return await pool().fetchrow(
        "SELECT telegram_id, user_id, role, account_status, created_at "
        "FROM user_accounts WHERE telegram_id=$1",
        int(telegram_id),
    )


async def get_access_verification_state(telegram_id: int):
    """One-query fast path for users whose access checks have already passed."""
    return await pool().fetchrow(
        """SELECT access_verified,role,account_status
           FROM user_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )


async def mark_access_verified(telegram_id: int) -> bool:
    """Mark access verified only while every authorization condition still holds."""
    result = await pool().execute(
        """UPDATE user_accounts ua
           SET access_verified=TRUE,updated_at=NOW()
           WHERE ua.telegram_id=$1
             AND ua.account_status='active'
             AND ua.role IN ('user','admin')
             AND EXISTS (
               SELECT 1 FROM x_linked_accounts xa
               WHERE xa.telegram_id=ua.telegram_id
             )
             AND (
               EXISTS (
                 SELECT 1 FROM reply_admins ra
                 WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
               )
               OR NOT EXISTS (
                 SELECT 1 FROM access_users au
                 WHERE au.telegram_id=ua.telegram_id AND au.active=FALSE
               )
             )
             AND (
               ua.role<>'admin'
               OR EXISTS (
                 SELECT 1 FROM reply_admins ra
                 WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
               )
               OR EXISTS (
                 SELECT 1 FROM access_users au
                 WHERE au.telegram_id=ua.telegram_id
                   AND au.active=TRUE AND au.role='admin'
               )
             )""",
        int(telegram_id),
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def get_user_profile(telegram_id: int):
    return await pool().fetchrow(
        """
        WITH accounts AS (
            SELECT ua.telegram_id, ua.user_id,
                   CASE
                     WHEN EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='super_admin') THEN 'super_admin'
                     WHEN EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                       OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin') THEN 'admin'
                     ELSE ua.role
                   END AS role,
                   ua.account_status, ua.created_at
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, 'active'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE AND NOT EXISTS(SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id)
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, 'active'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS(SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id)
        )
        SELECT a.telegram_id, a.user_id, a.role, a.account_status, a.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        WHERE a.telegram_id=$1
        GROUP BY a.telegram_id, a.user_id, a.role, a.account_status, a.created_at,
                 tp.display_name, tp.username
        """,
        int(telegram_id),
    )


async def find_user_account(identifier: str):
    value = str(identifier or "").strip()
    if not value:
        return None
    normalized = value.lstrip("@")
    return await pool().fetchrow(
        """
        WITH accounts AS (
            SELECT ua.telegram_id, ua.user_id,
                   CASE
                     WHEN EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='super_admin') THEN 'super_admin'
                     WHEN EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                       OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin') THEN 'admin'
                     ELSE ua.role
                   END AS role,
                   ua.account_status, ua.created_at
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, 'active'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE AND NOT EXISTS(SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id)
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, 'active'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS(SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id)
        )
        SELECT a.telegram_id, a.user_id, a.role, a.account_status, a.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        WHERE upper(COALESCE(a.user_id,''))=upper($1)
           OR (CASE WHEN $2 ~ '^[0-9]+$' THEN a.telegram_id::text=$2 ELSE FALSE END)
           OR lower(COALESCE(tp.username,''))=lower($3)
           OR lower(COALESCE(tp.display_name,''))=lower($3)
        GROUP BY a.telegram_id, a.user_id, a.role, a.account_status, a.created_at,
                 tp.display_name, tp.username
        ORDER BY a.created_at DESC LIMIT 1
        """,
        normalized, normalized, normalized,
    )


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_creator_filter_words(telegram_id: int) -> list[str]:
    value = await pool().fetchval(
        "SELECT style_json->'filter_words' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            value = []
    return [str(item).strip() for item in (value or []) if str(item).strip()]


async def set_creator_filter_words(telegram_id: int, filter_words: list[str]) -> None:
    from .filter_words import parse_filter_words

    clean = parse_filter_words(filter_words)
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('filter_words', $2::jsonb), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('filter_words', $2::jsonb),
            updated_at=NOW()
        """,
        int(telegram_id), json.dumps(clean, ensure_ascii=False),
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_user_delivered_replies(
    telegram_id: int,
    tweet_ids: list[str],
) -> dict[str, dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return {}
    rows = await pool().fetch(
        """SELECT request_id,tweet_id,reply_text,angle,provider
           FROM delivered_replies
           WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])""",
        int(telegram_id), ids,
    )
    return {
        str(row["tweet_id"]): {
            "request_id": str(row["request_id"]),
            "tweet_id": str(row["tweet_id"]),
            "text": str(row["reply_text"]),
            "angle": str(row["angle"] or ""),
            "provider": str(row["provider"] or "recovered"),
        }
        for row in rows
    }


async def get_charged_reply_request_ids(
    telegram_id: int,
    request_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in request_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """SELECT REPLACE(reference,'reply:','') AS request_id
           FROM credit_ledger
           WHERE telegram_id=$1 AND reference=ANY($2::text[])""",
        int(telegram_id), [f"reply:{value}" for value in ids],
    )
    return {str(row["request_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


async def create_admin_broadcast(
    initiated_by: int, source_chat_id: int, source_message_id: int, recipient_count: int
) -> int:
    return int(await pool().fetchval(
        """
        INSERT INTO admin_broadcast_runs(
            initiated_by,source_chat_id,source_message_id,recipient_count
        ) VALUES($1,$2,$3,$4) RETURNING id
        """,
        int(initiated_by), int(source_chat_id), int(source_message_id), int(recipient_count),
    ))


async def record_admin_broadcast_delivery(
    broadcast_id: int, recipient_telegram_id: int, message_id: int
) -> None:
    await pool().execute(
        """
        INSERT INTO admin_broadcast_deliveries(broadcast_id,recipient_telegram_id,message_id)
        VALUES($1,$2,$3)
        ON CONFLICT(broadcast_id,recipient_telegram_id) DO UPDATE
        SET message_id=EXCLUDED.message_id, deleted_at=NULL, delete_error=NULL
        """,
        int(broadcast_id), int(recipient_telegram_id), int(message_id),
    )


async def finish_admin_broadcast(broadcast_id: int, delivered: int, failed: int) -> None:
    await pool().execute(
        """
        UPDATE admin_broadcast_runs
        SET delivered_count=$2, failed_count=$3, completed_at=NOW()
        WHERE id=$1
        """,
        int(broadcast_id), int(delivered), int(failed),
    )


async def get_last_admin_broadcast():
    row = await pool().fetchrow(
        """
        SELECT r.*,
               COUNT(d.recipient_telegram_id)::BIGINT AS tracked_deliveries,
               COUNT(d.deleted_at)::BIGINT AS deleted_deliveries
        FROM admin_broadcast_runs r
        LEFT JOIN admin_broadcast_deliveries d ON d.broadcast_id=r.id
        GROUP BY r.id
        ORDER BY r.id DESC
        LIMIT 1
        """
    )
    return dict(row) if row else None


async def list_pending_admin_broadcast_deletions(broadcast_id: int) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT recipient_telegram_id,message_id
        FROM admin_broadcast_deliveries
        WHERE broadcast_id=$1 AND deleted_at IS NULL
        ORDER BY recipient_telegram_id
        """,
        int(broadcast_id),
    )
    return [dict(row) for row in rows]


async def mark_admin_broadcast_delivery_deleted(broadcast_id: int, recipient_telegram_id: int) -> None:
    await pool().execute(
        """
        UPDATE admin_broadcast_deliveries
        SET deleted_at=NOW(),delete_error=NULL
        WHERE broadcast_id=$1 AND recipient_telegram_id=$2
        """,
        int(broadcast_id), int(recipient_telegram_id),
    )


async def mark_admin_broadcast_delivery_delete_error(
    broadcast_id: int, recipient_telegram_id: int, error: str
) -> None:
    await pool().execute(
        """
        UPDATE admin_broadcast_deliveries
        SET delete_error=$3
        WHERE broadcast_id=$1 AND recipient_telegram_id=$2
        """,
        int(broadcast_id), int(recipient_telegram_id), str(error)[:500],
    )


# Noyra credit wallet and immutable ledger.
def _effective_daily_allowance(
    *,
    role: str,
    subscription_allowance: int | None,
    whitelisted: bool,
) -> int:
    """Return the daily generation credits granted by the user's highest access tier."""
    clean_role = str(role or "user").strip().lower()
    if clean_role in {"admin", "super_admin"}:
        return 200
    if subscription_allowance is not None and int(subscription_allowance) > 0:
        return min(500, int(subscription_allowance))
    # Whitelist currently grants no daily-credit benefit; only active subscriptions do.
    return 5


async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            COALESCE((
                SELECT CASE
                         WHEN s.pending_daily_allowance IS NOT NULL
                          AND s.pending_daily_allowance_date <= (NOW() AT TIME ZONE 'UTC')::date
                         THEN s.pending_daily_allowance
                         ELSE s.daily_allowance
                       END
                FROM user_subscriptions s
                WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()
                ORDER BY s.expires_at DESC
                LIMIT 1
            ),0) AS subscription_allowance,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    allowance = _effective_daily_allowance(
        role=str(access["role"] if access else "user"),
        subscription_allowance=int(access["subscription_allowance"] or 0) if access else 0,
        whitelisted=bool(access["whitelisted"]) if access else False,
    )
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def list_feedback_prompt_recipients(limit: int = 500) -> list[int]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id
        FROM user_accounts ua
        LEFT JOIN feedback_prompt_state fps ON fps.telegram_id=ua.telegram_id
        WHERE ua.account_status='active' AND ua.role='user'
          AND (
              EXISTS(
                  SELECT 1 FROM feedback_campaign_existing_users existing
                  WHERE existing.telegram_id=ua.telegram_id
              )
              OR ua.created_at <= NOW()-INTERVAL '10 days'
          )
          AND fps.submitted_at IS NULL
          AND fps.opted_out_at IS NULL
          AND (
              fps.remind_at <= NOW()
              OR (
                  fps.telegram_id IS NULL
                  AND (NOW() AT TIME ZONE 'UTC')::time >= TIME '10:00'
              )
          )
        ORDER BY COALESCE(fps.remind_at,ua.created_at),ua.telegram_id
        LIMIT $1
        """,
        max(1,min(int(limit),2000)),
    )
    return [int(row["telegram_id"]) for row in rows]


async def claim_feedback_prompt(telegram_id: int) -> bool:
    row = await pool().fetchrow(
        """
        INSERT INTO feedback_prompt_state(telegram_id,last_prompt_at,remind_at,updated_at)
        SELECT ua.telegram_id,NOW(),
               (
                   CASE
                       WHEN (
                           date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours'
                       ) AT TIME ZONE 'UTC' > NOW()
                       THEN (
                           date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours'
                       ) AT TIME ZONE 'UTC'
                       ELSE (
                           date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day' + INTERVAL '10 hours'
                       ) AT TIME ZONE 'UTC'
                   END
               ),NOW()
        FROM user_accounts ua
        WHERE ua.telegram_id=$1 AND ua.account_status='active' AND ua.role='user'
          AND (
              EXISTS(
                  SELECT 1 FROM feedback_campaign_existing_users existing
                  WHERE existing.telegram_id=ua.telegram_id
              )
              OR ua.created_at <= NOW()-INTERVAL '10 days'
          )
          AND (NOW() AT TIME ZONE 'UTC')::time >= TIME '10:00'
        ON CONFLICT(telegram_id) DO UPDATE SET
            last_prompt_at=NOW(),
            remind_at=(
                CASE
                    WHEN (
                        date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours'
                    ) AT TIME ZONE 'UTC' > NOW()
                    THEN (
                        date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '10 hours'
                    ) AT TIME ZONE 'UTC'
                    ELSE (
                        date_trunc('day',NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day' + INTERVAL '10 hours'
                    ) AT TIME ZONE 'UTC'
                END
            ),
            updated_at=NOW()
        WHERE feedback_prompt_state.submitted_at IS NULL
          AND feedback_prompt_state.opted_out_at IS NULL
          AND feedback_prompt_state.remind_at<=NOW()
        RETURNING telegram_id
        """,
        int(telegram_id),
    )
    return row is not None


async def dismiss_feedback_prompt(telegram_id: int) -> None:
    await pool().execute(
        """
        INSERT INTO feedback_prompt_state(telegram_id,opted_out_at,updated_at)
        VALUES($1,NOW(),NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            opted_out_at=NOW(),remind_at=NULL,updated_at=NOW()
        WHERE feedback_prompt_state.submitted_at IS NULL
        """,
        int(telegram_id),
    )


async def release_feedback_prompt_claim(telegram_id: int) -> None:
    await pool().execute(
        """
        UPDATE feedback_prompt_state
        SET remind_at=NOW()+INTERVAL '5 minutes',updated_at=NOW()
        WHERE telegram_id=$1 AND submitted_at IS NULL AND opted_out_at IS NULL
        """,
        int(telegram_id),
    )


async def get_feedback_submissions_page(limit: int = 1, offset: int = 0) -> tuple[list[dict], int]:
    async with pool().acquire() as conn:
        total = int(await conn.fetchval("SELECT COUNT(*) FROM user_feedback_submissions") or 0)
        rows = await conn.fetch(
            """
            SELECT id,telegram_id,display_name,username,feedback_text,created_at,rewarded_at
            FROM user_feedback_submissions
            ORDER BY created_at DESC,id DESC
            LIMIT $1 OFFSET $2
            """,
            max(1,min(int(limit),20)), max(0,int(offset)),
        )
    return [dict(row) for row in rows], total


async def release_feedback_prompt_claim(telegram_id: int) -> None:
    await pool().execute(
        """
        UPDATE feedback_prompt_state
        SET remind_at=NOW()+INTERVAL '5 minutes',updated_at=NOW()
        WHERE telegram_id=$1 AND submitted_at IS NULL
        """,
        int(telegram_id),
    )


async def create_feedback_submission(
    telegram_id: int, *, display_name: str, username: str | None, feedback_text: str
) -> int | None:
    row = await pool().fetchrow(
        """
        INSERT INTO user_feedback_submissions(
            telegram_id,display_name,username,feedback_text
        )
        VALUES($1,$2,$3,$4)
        ON CONFLICT(telegram_id) DO UPDATE SET
            display_name=EXCLUDED.display_name,
            username=EXCLUDED.username,
            feedback_text=EXCLUDED.feedback_text,
            updated_at=NOW()
        WHERE user_feedback_submissions.rewarded_at IS NULL
        RETURNING id
        """,
        int(telegram_id),str(display_name or "")[:256],
        str(username or "").strip().lstrip("@")[:64] or None,
        str(feedback_text).strip()[:3000],
    )
    return int(row["id"]) if row else None


async def reward_feedback_submission(submission_id: int) -> bool:
    """Award both feedback rewards exactly once after an admin has received the submission."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            submission = await conn.fetchrow(
                """
                SELECT id,telegram_id,rewarded_at
                FROM user_feedback_submissions WHERE id=$1 FOR UPDATE
                """,
                int(submission_id),
            )
            if not submission or submission["rewarded_at"] is not None:
                return False
            telegram_id = int(submission["telegram_id"])
            credited = await conn.fetchrow(
                """
                INSERT INTO credit_ledger(
                    telegram_id,amount,entry_type,reference,description,metadata
                )
                VALUES($1,250,'credit',$2,'Noyra feedback reward: reply credits',
                       '{"source":"feedback_reward","reward_type":"reply_credits"}'::jsonb)
                ON CONFLICT(reference) DO NOTHING
                RETURNING id
                """,
                telegram_id,f"feedback-reward-replies:{telegram_id}",
            )
            if credited:
                await conn.execute(
                    """
                    INSERT INTO credit_accounts(telegram_id,balance,updated_at)
                    VALUES($1,250,NOW())
                    ON CONFLICT(telegram_id) DO UPDATE SET
                        balance=credit_accounts.balance+250,updated_at=NOW()
                    """,
                    telegram_id,
                )
            bonus = await conn.fetchrow(
                """
                INSERT INTO x_views_bonus_grants(
                    campaign_id,telegram_id,bonus_credits,remaining_credits,awarded_at,expires_at
                )
                VALUES('feedback_reward_202612',$1,50,50,NOW(),'infinity'::timestamptz)
                ON CONFLICT(campaign_id,telegram_id) DO NOTHING
                RETURNING telegram_id
                """,
                telegram_id,
            )
            if bonus:
                await conn.execute(
                    """
                    UPDATE x_views_bonus_campaigns
                    SET recipients_count=recipients_count+1
                    WHERE campaign_id='feedback_reward_202612'
                    """
                )
            await conn.execute(
                """
                UPDATE user_feedback_submissions SET rewarded_at=NOW(),updated_at=NOW()
                WHERE id=$1
                """,
                int(submission_id),
            )
            await conn.execute(
                """
                INSERT INTO feedback_prompt_state(telegram_id,submitted_at,updated_at)
                VALUES($1,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    submitted_at=NOW(),updated_at=NOW()
                """,
                telegram_id,
            )
    return True


def _parse_credit_reconciliation_timestamp(value: str | datetime) -> datetime:
    """Convert the persisted UTC timestamp setting to an asyncpg datetime value."""
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def reconcile_credit_pools_daily(batch_size: int = 25) -> dict[str, int | str]:
    """Repair paid-credit classifications every 10 minutes in the background.

    A session advisory lock makes the worker safe across all Railway replicas.
    Each wallet is reconciled in its own short transaction so normal purchases
    and spends are never held behind one cohort-wide transaction.
    """
    lock_id = 642913580214
    setting_key = "credit_pool_reconciled_at_utc"
    clean_batch_size = max(1, min(int(batch_size), 200))
    async with pool().acquire() as conn:
        acquired = await conn.fetchval(
            "SELECT pg_try_advisory_lock($1::bigint)",
            lock_id,
        )
        if not acquired:
            return {"status": "busy", "processed": 0}
        try:
            last_completed_at = await conn.fetchval(
                "SELECT value FROM bot_settings WHERE key=$1",
                setting_key,
            )
            if last_completed_at:
                recently_completed = await conn.fetchval(
                    "SELECT NOW() < $1::timestamptz + INTERVAL '10 minutes'",
                    _parse_credit_reconciliation_timestamp(last_completed_at),
                )
                if recently_completed:
                    return {"status": "already_recent", "processed": 0}

            processed = 0
            last_telegram_id = 0
            while True:
                rows = await conn.fetch(
                    """SELECT telegram_id
                       FROM credit_accounts
                       WHERE telegram_id > $1
                       ORDER BY telegram_id
                       LIMIT $2""",
                    last_telegram_id, clean_batch_size,
                )
                if not rows:
                    break
                for account_row in rows:
                    telegram_id = int(account_row["telegram_id"])
                    async with conn.transaction():
                        await _reconcile_purchased_balance(conn, telegram_id)
                    processed += 1
                    last_telegram_id = telegram_id

            completed_at = str(await conn.fetchval("SELECT NOW()::text"))
            await conn.execute(
                """INSERT INTO bot_settings(key,value,updated_at)
                   VALUES($1,$2,NOW())
                   ON CONFLICT(key) DO UPDATE
                   SET value=EXCLUDED.value,updated_at=NOW()""",
                setting_key, completed_at,
            )
            return {"status": "completed", "processed": processed, "date": completed_at}
        finally:
            await conn.fetchval(
                "SELECT pg_advisory_unlock($1::bigint)",
                lock_id,
            )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       LEAST(GREATEST(COALESCE(c.purchased_balance,0),0), GREATEST(COALESCE(c.balance,0),0)) AS purchase_eligible,
                       COALESCE(t.balance,0) AS trial,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 100 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN trial_credit_accounts t ON t.telegram_id=u.telegram_id AND t.expires_at>NOW()
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    trial = int(row["trial"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN LEAST(1000,COALESCE((
                 SELECT CASE
                          WHEN s.pending_daily_allowance IS NOT NULL
                           AND s.pending_daily_allowance_date <= (NOW() AT TIME ZONE 'UTC')::date
                          THEN s.pending_daily_allowance
                          ELSE s.daily_allowance
                        END
                 FROM user_subscriptions s
                 WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW()
                 ORDER BY s.expires_at DESC
                 LIMIT 1
             ),5))
             ELSE 5
           END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    # Older daily-credit rows can retain a higher balance after an allowance reduction.
    # Never expose or count more daily credits than the user's current tier permits.
    daily = min(max(0, daily), max(0, daily_limit))
    purchase_eligible = int(row["purchase_eligible"]) if row else 0
    return {"daily": daily, "daily_limit": daily_limit, "trial": trial,
            "purchased": purchased, "purchase_eligible": purchase_eligible,
            "total": daily + trial + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,purchased_balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int, credit_pool: str = "pc") -> dict[str, int]:
    """Deduct only the selected persistent credit pool (P•C or G•C)."""
    credit_pool = str(credit_pool or "pc").strip().lower()
    if credit_pool not in {"pc", "gc"}:
        raise ValueError("Choose P•C or G•C.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance,purchased_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            purchased = min(max(0, int(row["purchased_balance"] or 0)), balance) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), purchased) if row else 0
            available = purchased if credit_pool == "pc" else balance - purchased
            deducted = available if amount is None else int(amount)
            pool_label = "P•C" if credit_pool == "pc" else "G•C"
            if deducted <= 0:
                raise ValueError(f"There are no {pool_label} credits to deduct.")
            if deducted > available:
                raise ValueError(f"User has only {available:,} {pool_label} credits.")
            new_balance = balance - deducted
            # P•C deductions also reduce the transferable subset. G•C deductions
            # leave P•C and its giftable balance untouched.
            new_giftable = min(max(0, giftable - deducted), purchased - deducted) if credit_pool == "pc" else giftable
            purchased_used = deducted if credit_pool == "pc" else 0
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,giftable_balance=$3,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "credit_pool": credit_pool,
                            "giftable_credits_removed": min(giftable, deducted) if credit_pool == "pc" else 0,
                            "purchased_credits_used": purchased_used}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable,
            "purchased_balance": purchased - purchased_used, "credit_pool": credit_pool}


async def create_x_views_order(telegram_id: int, *, order_id: str, post_url: str,
                               quantity: int, credits: int, delivery_type: str = "quick",
                               delivery_duration_seconds: int | None = None,
                               batch_plan: list[int] | None = None) -> dict | None:
    """Reserve eligible credits once for a Quick or scheduled multi-batch X Views order."""
    telegram_id, quantity, credits = int(telegram_id), int(quantity), int(credits)
    delivery_type = str(delivery_type or "quick").lower()
    if delivery_type not in {"quick", "slow"}:
        raise ValueError("Invalid X Views delivery type.")
    delivery_duration_seconds = int(delivery_duration_seconds or 0) if delivery_type == "slow" else None
    if delivery_type == "slow" and not 7200 <= delivery_duration_seconds <= 30 * 86400:
        raise ValueError("Slow Drip duration must be between 2 hours and 30 days.")
    if delivery_type == "slow":
        clean_batch_plan = [int(value) for value in (batch_plan or []) if int(value) > 0]
        if not clean_batch_plan or sum(clean_batch_plan) != quantity:
            raise ValueError("Slow Drip batch plan must cover the full order quantity.")
    else:
        clean_batch_plan = []
    started_at = datetime.now(timezone.utc) if delivery_type == "slow" else None
    deadline_at = started_at + timedelta(seconds=delivery_duration_seconds) if started_at else None
    finish_by = deadline_at - timedelta(minutes=45) if deadline_at else None
    batch_interval_seconds = None
    if delivery_type == "slow":
        finish_window_seconds = max(0, delivery_duration_seconds - 45 * 60)
        if len(clean_batch_plan) > 1:
            batch_interval_seconds = min(90 * 60, max(15 * 60, finish_window_seconds // (len(clean_batch_plan) - 1)))
        else:
            batch_interval_seconds = 90 * 60
    next_batch_at = started_at + timedelta(seconds=batch_interval_seconds) if started_at else None
    order_id = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            expected_rate = await x_views_credits_per_1000(telegram_id, delivery_type, conn=conn)
            expected_credits = (quantity * expected_rate + 999) // 1000
            if credits != expected_credits:
                raise ValueError("Invalid X Views price for this account.")
            existing = await conn.fetchrow("SELECT * FROM x_views_orders WHERE id=$1 FOR UPDATE", order_id)
            if existing:
                # A reservation ID is single-use. Never let a retried callback submit the same provider order again.
                return None if int(existing["telegram_id"]) == telegram_id else None

            await reject_duplicate_active_order(conn, service="views", post_url=post_url)

            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,0,0,0,NOW()) ON CONFLICT(telegram_id) DO NOTHING""",
                telegram_id,
            )
            await _reconcile_purchased_balance(conn, telegram_id)
            account = await conn.fetchrow(
                "SELECT balance,giftable_balance,purchased_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            grants = await conn.fetch(
                """SELECT campaign_id,remaining_credits FROM x_views_bonus_grants
                   WHERE telegram_id=$1 AND expires_at>NOW() AND remaining_credits>0
                   ORDER BY expires_at,awarded_at FOR UPDATE""",
                telegram_id,
            )
            bonus_available = sum(int(row["remaining_credits"]) for row in grants)
            bonus_used = min(bonus_available, credits)
            purchased_used = credits - bonus_used
            balance = int(account["balance"] or 0) if account else 0
            purchased_balance = int(account["purchased_balance"] or 0) if account else 0
            if balance < purchased_used or purchased_balance < purchased_used:
                return None

            remaining_bonus_to_spend = bonus_used
            bonus_allocation = []
            for grant in grants:
                if remaining_bonus_to_spend <= 0:
                    break
                available = int(grant["remaining_credits"])
                take = min(available, remaining_bonus_to_spend)
                if take:
                    changed = await conn.fetchval(
                        """UPDATE x_views_bonus_grants
                           SET remaining_credits=remaining_credits-$3
                           WHERE campaign_id=$1 AND telegram_id=$2 AND remaining_credits >= $3
                           RETURNING campaign_id""",
                        str(grant["campaign_id"]), telegram_id, take,
                    )
                    if changed is None:
                        return None
                    bonus_allocation.append({"campaign_id":str(grant["campaign_id"]),"credits":take})
                    remaining_bonus_to_spend -= take
            if remaining_bonus_to_spend:
                return None

            giftable = min(purchased_balance, int(account["giftable_balance"] or 0)) if account else 0
            giftable_used = min(giftable, purchased_used)
            if purchased_used:
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           purchased_balance=GREATEST(0,COALESCE(purchased_balance,0)-$2),
                           giftable_balance=GREATEST(0,giftable_balance-$3),
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    telegram_id, purchased_used, giftable_used,
                )
                await conn.execute(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'debit',$3,'X Views order',$4::jsonb)""",
                    telegram_id, -purchased_used, f"xviews:{order_id}",
                    json.dumps({"source":"x_views_order","order_id":str(order_id),
                                "purchased_credits_used":purchased_used,
                                "giftable_credits_used":giftable_used,
                                "x_views_bonus_credits_used":bonus_used,
                                "x_views_bonus_allocation":bonus_allocation}),
                )

            row = await conn.fetchrow(
                """INSERT INTO x_views_orders(
                       id,telegram_id,post_url,quantity,credits,x_views_bonus_credits_used,x_views_bonus_allocation,
                       delivery_type,delivery_duration_seconds,delivery_started_at,delivery_deadline_at,
                       delivery_finish_by,delivery_next_batch_at,delivery_state,status
                   ) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$12,$14,$13::jsonb,'submitting') RETURNING *""",
                order_id, telegram_id, post_url, quantity, credits, bonus_used, json.dumps(bonus_allocation),
                delivery_type, delivery_duration_seconds, started_at, deadline_at, finish_by,
                json.dumps({
                    "total_views": quantity,
                    "remaining_views": quantity,
                    "completed_views": 0,
                    "initial_batch_quantity": clean_batch_plan[0] if clean_batch_plan else None,
                    "batch_plan": clean_batch_plan,
                    "batch_interval_seconds": batch_interval_seconds,
                    "remaining_batch_plan": clean_batch_plan[1:] if clean_batch_plan else [],
                    "batches": [],
                    "next_batch_number": 1,
                }),
                next_batch_at,
            )
            return dict(row)


async def get_x_views_order(order_id: str) -> dict | None:
    """Fetch one X Views order for a guarded Super Admin action."""
    row = await pool().fetchrow(
        "SELECT * FROM x_views_orders WHERE id=$1",
        uuid.UUID(str(order_id)),
    )
    return dict(row) if row else None


async def update_x_views_order(order_id: str, *, status: str, provider: str | None = None,
                               provider_order_id: str | None = None,
                               provider_response: dict | None = None) -> None:
    order_id = uuid.UUID(str(order_id))
    await pool().execute(
        """UPDATE x_views_orders
           SET status=$2, provider=COALESCE($3,provider),
               provider_order_id=COALESCE($4,provider_order_id),
               provider_response=$5::jsonb, updated_at=NOW()
           WHERE id=$1""",
        order_id, status, provider, provider_order_id,
        json.dumps(provider_response or {}),
    )


async def refund_x_views_order(order_id: str, *, reason: str) -> bool:
    """Idempotently restore purchased and promotional credits to their original wallets."""
    order_id = uuid.UUID(str(order_id))
    async with pool().acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow(
                "SELECT * FROM x_views_orders WHERE id=$1 FOR UPDATE", order_id
            )
            if not order or order["status"] == "refunded":
                return False
            if order["status"] not in {"rejected", "failed", "cancelled"}:
                return False

            bonus_used = int(order.get("x_views_bonus_credits_used") or 0)
            purchased_used = max(0, int(order["credits"]) - bonus_used)
            giftable_used = 0

            if purchased_used:
                debit = await conn.fetchrow(
                    "SELECT metadata FROM credit_ledger WHERE reference=$1",
                    f"xviews:{order_id}",
                )
                raw_metadata = debit["metadata"] if debit else {}
                if isinstance(raw_metadata, str):
                    try:
                        raw_metadata = json.loads(raw_metadata)
                    except (TypeError, ValueError):
                        raw_metadata = {}
                metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
                giftable_used = int(metadata.get("giftable_credits_used", 0))
                inserted = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'X Views order refund',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    int(order["telegram_id"]), purchased_used,
                    f"xviews-refund:{order_id}",
                    json.dumps({"source":"x_views_refund","order_id":str(order_id),
                                "purchased_credits_restored":purchased_used,
                                "giftable_credits_restored":giftable_used,
                                "reason":reason[:300]}),
                )
                if not inserted:
                    await conn.execute(
                        "UPDATE x_views_orders SET status='refunded',updated_at=NOW() WHERE id=$1",
                        order_id,
                    )
                    return False
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance+$2,
                           purchased_balance=COALESCE(purchased_balance,0)+$2,
                           giftable_balance=LEAST(balance+$2,giftable_balance+$3),
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(order["telegram_id"]), purchased_used, giftable_used,
                )

            allocation = order.get("x_views_bonus_allocation") or []
            if isinstance(allocation, str):
                allocation = json.loads(allocation)
            for grant in allocation:
                await conn.execute(
                    """UPDATE x_views_bonus_grants
                       SET remaining_credits=LEAST(bonus_credits,remaining_credits+$3)
                       WHERE campaign_id=$1 AND telegram_id=$2""",
                    str(grant["campaign_id"]), int(order["telegram_id"]), int(grant["credits"]),
                )

            await conn.execute(
                "UPDATE x_views_orders SET status='refunded',updated_at=NOW() WHERE id=$1",
                order_id,
            )
            return True


async def list_x_views_admin_orders(*, order_filter: str, limit: int = 10, offset: int = 0) -> list[dict]:
    """List X Views orders for Super Admin status pages with safe pagination.

    Slow Drip orders remain in Processing until their full requested quantity
    has been delivered, even if an individual provider batch reports completed.
    """
    order_filter = str(order_filter or "").strip().lower()
    slow_incomplete_clause = """(
        o.delivery_type='slow'
        AND COALESCE(
            (o.delivery_state->>'remaining_views')::bigint,
            GREATEST(
                o.quantity::bigint
                - COALESCE((o.delivery_state->>'completed_views')::bigint, 0),
                0
            )
        ) > 0
    )"""
    if order_filter == "completed":
        status_clause = (
            f"(o.status IN ('completed','complete','success','successful','finished') AND NOT {slow_incomplete_clause}) "
            "OR o.status IN ('cancelled','canceled','refunded')"
        )
    elif order_filter == "processing":
        status_clause = (
            "("
            "o.status IN ('submitting','pending','processing','checking','in_progress',"
            "'in progress','partial','queued','awaiting') "
            f"OR (o.status NOT IN ('cancelled','canceled','refunded','rejected','failed') AND {slow_incomplete_clause})"
            ")"
        )
    else:
        raise ValueError("Unsupported X Views admin order filter.")
    rows = await pool().fetch(
        f"""SELECT o.id,o.telegram_id,o.post_url,o.quantity,o.credits,
                   CASE
                       WHEN o.status='refunded' AND lower(o.provider_response->>'status') IN ('canceled','cancelled')
                           THEN 'cancelled'
                       ELSE o.status
                   END AS status,
                   o.created_at,
                   o.provider,o.provider_order_id,o.delivery_type,o.delivery_state,
                   COALESCE(tp.display_name,tp.username,'Unknown') AS display_name,
                   tp.username
            FROM x_views_orders o
            LEFT JOIN telegram_profiles tp ON tp.telegram_id=o.telegram_id
            WHERE {status_clause}
            ORDER BY o.created_at DESC,o.id DESC
            LIMIT $1 OFFSET $2""",
        max(1, min(int(limit), 11)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def list_x_views_orders(telegram_id: int, limit: int = 10000) -> list[dict]:
    """Return a user's full order history for status-aware client pagination."""
    rows = await pool().fetch(
        """SELECT id,quantity,credits,status,created_at,provider,provider_order_id,post_url,provider_response,delivery_type,delivery_state
           FROM x_views_orders WHERE telegram_id=$1
           ORDER BY created_at DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 10000)),
    )
    return [dict(row) for row in rows]


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            active_subscription = await conn.fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM user_subscriptions
                     WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
                   )""",
                int(telegram_id),
            )
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            remaining = amount - daily_used

            trial_row = await conn.fetchrow(
                """SELECT balance,expires_at FROM trial_credit_accounts
                   WHERE telegram_id=$1 FOR UPDATE""",
                int(telegram_id),
            )
            trial_available = (
                int(trial_row["balance"])
                if trial_row and trial_row["expires_at"] > datetime.now(timezone.utc)
                else 0
            )
            trial_used = min(trial_available, remaining)
            permanent_needed = remaining - trial_used

            account = None
            if permanent_needed:
                account = await conn.fetchrow(
                    "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < permanent_needed:
                    return False

            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            if trial_used:
                await conn.execute(
                    "UPDATE trial_credit_accounts SET balance=balance-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), trial_used,
                )
            giftable_used = 0
            if permanent_needed:
                giftable_used = min(int(account["giftable_balance"] or 0), permanent_needed)
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                                                      giftable_balance=GREATEST(0,giftable_balance-$3),
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), permanent_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "trial_credits_used": trial_used,
                    "purchased_credits_used": permanent_needed,
                    "giftable_credits_used": giftable_used,
                    # Daily allowance is the subscription pool only while a paid subscription is active.
                    "subscription_credits_used": daily_used if active_subscription else 0,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            # Scope reward idempotency keys to this account lifecycle. Historical
            # anonymized ledger rows remain intact when a Telegram account is
            # deleted, so Telegram ID alone is not a safe unique reward key.
            account_user_id = await conn.fetchval(
                "SELECT user_id FROM user_accounts WHERE telegram_id=$1",
                telegram_id,
            )
            if not account_user_id:
                raise RuntimeError("New user account is missing its Noyra ID")
            lifecycle_key = str(account_user_id)

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}:{lifecycle_key}"
                trial_metadata = json.dumps({
                    "source": "signup_trial",
                    "launch_position": position,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(days=14)).isoformat(),
                })
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Signup trial reward #{position}", trial_metadata,
                )
                if not credited:
                    # A previous account lifecycle may have left an anonymized row
                    # with a colliding reference. Never silently report a reward
                    # that was not actually credited.
                    recovery_ref = f"{ref}:recovery"
                    credited = await conn.fetchrow(
                        """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                           VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                           ON CONFLICT(reference) DO NOTHING RETURNING id""",
                        telegram_id, bonus, recovery_ref,
                        f"Signup trial reward #{position}", trial_metadata,
                    )
                if not credited:
                    raise RuntimeError(
                        f"Could not create signup trial ledger entry for Telegram ID {telegram_id}"
                    )
                await conn.execute(
                        """INSERT INTO trial_credit_accounts(telegram_id,balance,expires_at,updated_at)
                           VALUES($1,$2,NOW()+INTERVAL '14 days',NOW())
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=trial_credit_accounts.balance+EXCLUDED.balance,
                               expires_at=GREATEST(trial_credit_accounts.expires_at,EXCLUDED.expires_at),
                               updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}:{lifecycle_key}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if not credited:
                    recovery_ref = f"referral-signup-bonus:{telegram_id}:{lifecycle_key}:recovery"
                    credited = await conn.fetchrow(
                        """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                           VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                           ON CONFLICT(reference) DO NOTHING RETURNING id""",
                        telegram_id, referral_signup_bonus, recovery_ref,
                        json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role, "recovery": True}),
                    )
                if not credited:
                    raise RuntimeError(
                        f"Could not create admin referral signup bonus for Telegram ID {telegram_id}"
                    )
                await conn.execute(
                    """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                       ON CONFLICT(telegram_id) DO UPDATE
                       SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                    telegram_id, referral_signup_bonus,
                )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}:{lifecycle_key}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if not credited:
                    recovery_ref = f"referral-signup:{telegram_id}:{lifecycle_key}:recovery"
                    credited = await conn.fetchrow(
                        """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                           VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                           ON CONFLICT(reference) DO NOTHING RETURNING id""",
                        referrer, recovery_ref,
                        json.dumps({"referred_user_id": telegram_id, "recovery": True}),
                    )
                if not credited:
                    raise RuntimeError(
                        f"Could not create referral reward for referrer {referrer}"
                    )
                await conn.execute(
                    """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                       ON CONFLICT(telegram_id) DO UPDATE
                       SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                    referrer,
                )
                referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 5, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """WITH account_limits AS (
                   SELECT ua.telegram_id,
                          CASE
                              WHEN ua.role='admin'
                                OR EXISTS(SELECT 1 FROM reply_admins ra
                                          WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                OR EXISTS(SELECT 1 FROM access_users au
                                          WHERE au.telegram_id=ua.telegram_id
                                            AND au.active=TRUE AND au.role='admin')
                              THEN 200
                              WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                          WHERE s.telegram_id=ua.telegram_id
                                            AND s.status='active' AND s.expires_at>NOW())
                              THEN 5
                               ELSE 5
                          END AS daily_limit,
                          EXISTS(SELECT 1 FROM user_subscriptions s
                                 WHERE s.telegram_id=ua.telegram_id
                                   AND s.status='active' AND s.expires_at>NOW()) AS has_subscription,
                          CASE WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                       WHERE s.telegram_id=ua.telegram_id
                                         AND s.status='active' AND s.expires_at>NOW())
                               THEN COALESCE((
                                   SELECT s.daily_allowance
                                   FROM user_subscriptions s
                                   WHERE s.telegram_id=ua.telegram_id
                                     AND s.status='active' AND s.expires_at>NOW()
                                   ORDER BY s.expires_at DESC LIMIT 1
                               ),500)
                               ELSE 0
                          END AS subscription_limit
                   FROM user_accounts ua
                   WHERE ua.role <> 'super_admin'
               ), wallet AS (
                   SELECT al.*,
                          GREATEST(COALESCE(c.balance,0),0) + GREATEST(COALESCE(t.balance,0),0) AS wallet_balance,
                          LEAST(GREATEST(COALESCE(c.purchased_balance,0),0),
                                GREATEST(COALESCE(c.balance,0),0)) AS paid,
                          CASE WHEN al.has_subscription
                               THEN LEAST(al.subscription_limit,
                                          GREATEST(COALESCE(d.remaining,al.subscription_limit),0))
                               ELSE 0 END AS subscription_remaining,
                          CASE WHEN al.has_subscription THEN 0
                               ELSE LEAST(al.daily_limit,
                                          GREATEST(COALESCE(d.remaining,al.daily_limit),0))
                          END AS daily
                   FROM account_limits al
                   LEFT JOIN credit_accounts c ON c.telegram_id=al.telegram_id
                   LEFT JOIN trial_credit_accounts t
                     ON t.telegram_id=al.telegram_id AND t.expires_at>NOW()
                   LEFT JOIN daily_credit_allowances d
                     ON d.telegram_id=al.telegram_id
                    AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
               )
               SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      w.wallet_balance,
                      w.paid,
                      GREATEST(w.wallet_balance-w.paid,0) AS bonus,
                      w.has_subscription,
                      w.subscription_remaining,
                      CASE WHEN w.has_subscription THEN w.subscription_limit ELSE 0 END AS subscription_limit,
                      w.daily,w.daily_limit
               FROM user_accounts ua
               JOIN wallet w ON w.telegram_id=ua.telegram_id
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (w.wallet_balance+w.subscription_remaining+w.daily) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """WITH account_limits AS (
                   SELECT ua.telegram_id,
                          CASE
                              WHEN ua.role='admin'
                                OR EXISTS(SELECT 1 FROM reply_admins ra
                                          WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                OR EXISTS(SELECT 1 FROM access_users au
                                          WHERE au.telegram_id=ua.telegram_id
                                            AND au.active=TRUE AND au.role='admin')
                              THEN 200
                              WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                          WHERE s.telegram_id=ua.telegram_id
                                            AND s.status='active' AND s.expires_at>NOW())
                              THEN 5
                               ELSE 5
                          END AS daily_limit,
                          EXISTS(SELECT 1 FROM user_subscriptions s
                                 WHERE s.telegram_id=ua.telegram_id
                                   AND s.status='active' AND s.expires_at>NOW()) AS has_subscription,
                          CASE WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                       WHERE s.telegram_id=ua.telegram_id
                                         AND s.status='active' AND s.expires_at>NOW())
                               THEN COALESCE((
                                   SELECT s.daily_allowance
                                   FROM user_subscriptions s
                                   WHERE s.telegram_id=ua.telegram_id
                                     AND s.status='active' AND s.expires_at>NOW()
                                   ORDER BY s.expires_at DESC LIMIT 1
                               ),500)
                               ELSE 0
                          END AS subscription_limit
                   FROM user_accounts ua
                   WHERE ua.role <> 'super_admin'
               ), wallet AS (
                   SELECT al.*,
                          GREATEST(COALESCE(c.balance,0),0) + GREATEST(COALESCE(t.balance,0),0) AS wallet_balance,
                          LEAST(GREATEST(COALESCE(c.purchased_balance,0),0),
                                GREATEST(COALESCE(c.balance,0),0)) AS paid,
                          CASE WHEN al.has_subscription
                               THEN LEAST(al.subscription_limit,
                                          GREATEST(COALESCE(d.remaining,al.subscription_limit),0))
                               ELSE 0 END AS subscription_remaining,
                          CASE WHEN al.has_subscription THEN 0
                               ELSE LEAST(al.daily_limit,
                                          GREATEST(COALESCE(d.remaining,al.daily_limit),0))
                          END AS daily
                   FROM account_limits al
                   LEFT JOIN credit_accounts c ON c.telegram_id=al.telegram_id
                   LEFT JOIN trial_credit_accounts t
                     ON t.telegram_id=al.telegram_id AND t.expires_at>NOW()
                   LEFT JOIN daily_credit_allowances d
                     ON d.telegram_id=al.telegram_id
                    AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
               )
               SELECT COUNT(*) AS total,
                      COALESCE(SUM(w.wallet_balance),0) AS total_wallet,
                      COALESCE(SUM(w.paid),0) AS total_paid,
                      COALESCE(SUM(GREATEST(w.wallet_balance-w.paid,0)),0) AS total_bonus,
                      COALESCE(SUM(w.subscription_remaining),0) AS total_subscription,
                      COALESCE(SUM(w.daily),0) AS total_daily,
                      COALESCE(SUM(w.wallet_balance+w.subscription_remaining+w.daily),0) AS total_available
               FROM wallet w"""
        )
    return {
        "total": int(summary["total"] or 0),
        "total_wallet": int(summary["total_wallet"] or 0),
        "total_paid": int(summary["total_paid"] or 0),
        "total_bonus": int(summary["total_bonus"] or 0),
        "total_subscription": int(summary["total_subscription"] or 0),
        "total_daily": int(summary["total_daily"] or 0),
        "total_available": int(summary["total_available"] or 0),
        "items": [
            {
                **dict(row),
                "wallet_balance": int(row["wallet_balance"] or 0),
                "paid": int(row["paid"] or 0),
                "bonus": int(row["bonus"] or 0),
                "has_subscription": bool(row["has_subscription"]),
                "subscription_remaining": int(row["subscription_remaining"] or 0),
                "subscription_limit": int(row["subscription_limit"] or 0),
                "daily": int(row["daily"] or 0),
                "daily_limit": int(row["daily_limit"] or 5),
                # Bal is the persistent wallet only: P•C + G•C. Sub and Daily are separate allowances.
                "available": int(row["wallet_balance"] or 0),
            }
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


def _decode_json_object(value) -> dict:
    """Normalize asyncpg JSON/JSONB values to a dictionary."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Refresh the ledger-derived P•C cache before exposing transferable credits.
    await get_credit_balances(telegram_id)
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(purchased_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance,purchased_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            paid_balance = min(balance, max(0, int(wallet["purchased_balance"]))) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), paid_balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            purchased_used = min(max(0, int(wallet["purchased_balance"] or 0)), amount)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount,
                            "purchased_credits_used": purchased_used}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            debit = await conn.fetchrow(
                "SELECT metadata FROM credit_ledger WHERE reference=$1",
                f"gift-send:{gift_id}",
            )
            debit_metadata = debit["metadata"] if debit else {}
            if isinstance(debit_metadata, str):
                try:
                    debit_metadata = json.loads(debit_metadata)
                except Exception:
                    debit_metadata = {}
            purchased_restored = min(
                amount, max(0, int((debit_metadata or {}).get("purchased_credits_used", 0)))
            )
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift",
                            "recipient_telegram_id": int(gift["recipient_telegram_id"]),
                            "purchased_credits_restored": purchased_restored}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def set_bot_setting(key: str, value: str) -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES($1,$2,NOW())
        ON CONFLICT(key) DO UPDATE
        SET value=EXCLUDED.value,updated_at=NOW()
        """,
        str(key),
        str(value),
    )


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _deepseek_flash_rates(at: datetime | None = None) -> tuple[Decimal, Decimal] | None:
    """Return DeepSeek V4.1 Flash rates (USD per million tokens) for the request time."""
    moment = at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    peak = (
        moment.isoweekday() <= 5
        and (
            (1 <= moment.hour < 4)
            or (6 <= moment.hour < 10)
        )
    )
    return (
        (Decimal("0.30"), Decimal("1.20"))
        if peak
        else (Decimal("0.15"), Decimal("0.60"))
    )


def _model_cost_usd(
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    at: datetime | None = None,
) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        model_key = str(model or "").strip().lower()
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        # Explicit operator-configured rates always take precedence.
        rates = next(
            (
                value for key, value in pricing.items()
                if str(key).strip().lower() == model_key
            ),
            None,
        )
        if isinstance(rates, dict):
            input_rate = Decimal(str(rates["input_per_million_usd"]))
            output_rate = Decimal(str(rates["output_per_million_usd"]))
        elif model_key in {
            "deepseek-v4-flash",
            "deepseek-v4-flash-vision-exp",
            "deepseek-flash",
            "deepseek/deepseek-v4-flash",
            "deepseek/deepseek-flash",
        }:
            input_rate, output_rate = _deepseek_flash_rates(at)
        else:
            return None
        if input_rate < 0 or output_rate < 0:
            return None
        return (
            Decimal(int(input_tokens or 0)) * input_rate
            + Decimal(int(output_tokens or 0)) * output_rate
        ) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    # Backfill historical DeepSeek events that were stored before built-in
    # model pricing existed. Price each event at its original UTC timestamp.
    await pool().execute(
        """UPDATE provider_usage_events
           SET estimated_cost_usd = (
               input_tokens * CASE
                   WHEN EXTRACT(ISODOW FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 5
                    AND (
                        (created_at AT TIME ZONE 'UTC')::time >= TIME '01:00'
                        AND (created_at AT TIME ZONE 'UTC')::time < TIME '04:00'
                        OR
                        (created_at AT TIME ZONE 'UTC')::time >= TIME '06:00'
                        AND (created_at AT TIME ZONE 'UTC')::time < TIME '10:00'
                    )
                   THEN 0.30 ELSE 0.15
               END
               + output_tokens * CASE
                   WHEN EXTRACT(ISODOW FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 5
                    AND (
                        (created_at AT TIME ZONE 'UTC')::time >= TIME '01:00'
                        AND (created_at AT TIME ZONE 'UTC')::time < TIME '04:00'
                        OR
                        (created_at AT TIME ZONE 'UTC')::time >= TIME '06:00'
                        AND (created_at AT TIME ZONE 'UTC')::time < TIME '10:00'
                    )
                   THEN 1.20 ELSE 0.60
               END
           ) / 1000000.0
           WHERE estimated_cost_usd IS NULL
             AND input_tokens IS NOT NULL
             AND output_tokens IS NOT NULL
             AND LOWER(provider) = 'deepseek'
             AND LOWER(model) IN (
                 'deepseek-v4-flash',
                 'deepseek-v4-flash-vision-exp',
                 'deepseek-flash',
                 'deepseek/deepseek-v4-flash',
                 'deepseek/deepseek-flash'
             )
             AND created_at >= NOW() - ($1::int * INTERVAL '1 day')""",
        clean_days,
    )
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance)
                   VALUES($1,$2,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       purchased_balance=credit_accounts.purchased_balance+EXCLUDED.purchased_balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }
async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    access = await conn.fetchrow(
        """
        SELECT
            CASE
                WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
                  OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
                  OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
                ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
            END AS role,
            EXISTS(SELECT 1 FROM user_subscriptions s
                   WHERE s.telegram_id=$1 AND s.status='active' AND s.expires_at>NOW()) AS subscribed,
            EXISTS(SELECT 1 FROM subscription_whitelist w
                   WHERE w.telegram_id=$1 AND w.enabled=TRUE) AS whitelisted
        """,
        int(telegram_id),
    )
    role = str(access["role"] if access else "user")
    if role == "admin":
        allowance = 200
    elif access and access["subscribed"]:
        allowance = 500
    else:
        allowance = 10
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )
    await conn.execute(
        """
        UPDATE daily_credit_allowances d
        SET remaining=GREATEST(0, $2 - COALESCE((
            SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
            FROM credit_ledger cl
            WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
              AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
              AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        ),0)), updated_at=NOW()
        WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
        """,
        int(telegram_id), allowance,
    )


async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE WHEN u.role='admin'
                                  OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                                  OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                            THEN 200 ELSE 5 END AS daily_limit
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    purchased = int(row["purchased"]) if row else 0
    daily = int(row["daily"]) if row else 0
    daily_limit = int(await pool().fetchval(
        """SELECT CASE
             WHEN u.role='admin'
               OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
               OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
             THEN 200
             WHEN EXISTS(SELECT 1 FROM user_subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW())
             THEN 500
             ELSE 5 END
           FROM user_accounts u WHERE u.telegram_id=$1""",
        int(telegram_id),
    ) or 5)
    return {"daily": daily, "daily_limit": daily_limit, "purchased": purchased, "total": daily + purchased}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = str(reference).startswith("payment:")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                                              giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if transferable else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            # Repair any legacy overstatement before applying transferability changes.
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = balance - giftable if amount is None else min(int(amount), balance - giftable)
                if amount is not None and int(amount) > balance - giftable:
                    raise ValueError(f"Only {balance - giftable:,} credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int) -> dict[str, int]:
    """Deduct purchased credits, preserving daily allowance and keeping giftable balance valid."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            giftable = min(max(0, int(row["giftable_balance"])), balance) if row else 0
            deducted = balance if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError("There are no purchased credits to deduct.")
            if deducted > balance:
                raise ValueError(f"User has only {balance:,} purchased credits.")
            new_balance = balance - deducted
            # Keep the transferable portion within the remaining purchased balance,
            # including accounts whose legacy giftable value was already inconsistent.
            new_giftable = min(max(0, giftable - deducted), new_balance)
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                                              giftable_balance=$4,updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, purchased_used, new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source": "admin_adjustment", "admin_telegram_id": int(admin_telegram_id),
                            "giftable_credits_removed": min(giftable, deducted)}),
            )
    return {"amount": deducted, "balance": new_balance, "giftable_balance": new_giftable}


async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            daily_available = int(daily["remaining"]) if daily else 0
            daily_used = min(daily_available, amount)
            purchased_needed = amount - daily_used

            account = None
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                if not account or int(account["balance"]) < purchased_needed:
                    return False

            # Recheck the idempotency key after acquiring both balance locks.
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    "UPDATE daily_credit_allowances SET remaining=remaining-$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), daily_used,
                )
            giftable_used = 0
            if purchased_needed:
                account = await conn.fetchrow(
                    "SELECT giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                giftable_used = min(
                    int(account["giftable_balance"]) if account else 0,
                    purchased_needed,
                )
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           giftable_balance=giftable_balance-$3,
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), purchased_needed, giftable_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "daily_credits_used": daily_used,
                    "purchased_credits_used": purchased_needed,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COALESCE(c.balance,0) AS purchased,
                      CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                      = (NOW() AT TIME ZONE 'UTC')::date
                           THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END)
                           ELSE CASE WHEN ua.role='admin'
                                      OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                      OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                 THEN 200 ELSE 5 END
                      END AS daily,
                      CASE WHEN ua.role='admin'
                                 OR EXISTS(SELECT 1 FROM reply_admins ra
                                           WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                 OR EXISTS(SELECT 1 FROM access_users au
                                           WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END AS daily_limit
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (COALESCE(c.balance,0) +
                         CASE WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                          = (NOW() AT TIME ZONE 'UTC')::date
                              THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                              ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END END) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(COALESCE(c.balance,0)),0) AS total_purchased,
                      COALESCE(SUM(CASE
                          WHEN COALESCE(d.allowance_date,(NOW() AT TIME ZONE 'UTC')::date)
                                    = (NOW() AT TIME ZONE 'UTC')::date
                          THEN COALESCE(d.remaining,CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END)
                          ELSE CASE WHEN ua.role='admin'
                                          OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                          OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=ua.telegram_id AND au.active=TRUE AND au.role='admin')
                                     THEN 200 ELSE 5 END
                      END),0) AS total_daily
               FROM user_accounts ua
               LEFT JOIN credit_accounts c ON c.telegram_id=ua.telegram_id
               LEFT JOIN daily_credit_allowances d ON d.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'"""
        )
    purchased = int(summary["total_purchased"] or 0)
    daily = int(summary["total_daily"] or 0)
    return {
        "total": int(summary["total"] or 0),
        "total_purchased": purchased,
        "total_daily": daily,
        "total_available": purchased + daily,
        "items": [
            {**dict(row), "purchased": int(row["purchased"] or 0),
             "daily": int(row["daily"] or 0), "daily_limit": int(row["daily_limit"] or 5),
             "available": int(row["purchased"] or 0) + int(row["daily"] or 0)}
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            wallet = await conn.fetchrow(
                "SELECT balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,giftable_balance=giftable_balance-$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = pricing.get(model)
        if not isinstance(rates, dict):
            return None
        input_rate = Decimal(str(rates["input_per_million_usd"]))
        output_rate = Decimal(str(rates["output_per_million_usd"]))
        if input_rate < 0 or output_rate < 0:
            return None
        return (Decimal(int(input_tokens or 0)) * input_rate + Decimal(int(output_tokens or 0)) * output_rate) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(*, request_id: str, telegram_id: int, provider: str, model: str,
                              request_type: str, mode: str, input_tokens: int | None,
                              output_tokens: int | None, total_tokens: int | None) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    cost = _model_cost_usd(model, input_tokens, output_tokens)
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    rows = await pool().fetch(
        """SELECT (created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  telegram_id,provider,model,mode,request_type,COUNT(*) AS calls,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(total_tokens),0) AS total_tokens,
                  SUM(estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events
           WHERE created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,telegram_id,provider,model,mode,request_type
           ORDER BY usage_date DESC,provider,model,mode,request_type,telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,giftable_balance)
                   VALUES($1,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def set_user_account_status(telegram_id: int, account_status: str) -> bool:
    status = str(account_status or "").strip().lower()
    if status not in {"active", "suspended"}:
        raise ValueError("Account status must be active or suspended")
    result = await pool().execute(
        "UPDATE user_accounts SET account_status=$2,updated_at=NOW() WHERE telegram_id=$1 AND role='user'",
        int(telegram_id), status,
    )
    try:
        return int(str(result).split()[-1]) > 0
    except (TypeError, ValueError, IndexError):
        return False


async def list_user_accounts(limit: int = 20, offset: int = 0) -> list[dict]:
    rows = await pool().fetch(
        """
        SELECT ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
               tp.display_name, tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS generations_today,
               COUNT(DISTINCT dr.tweet_id) AS generations_total
        FROM user_accounts ua
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
        GROUP BY ua.telegram_id, ua.user_id, ua.role, ua.account_status, ua.created_at,
                 tp.display_name, tp.username
        ORDER BY ua.created_at DESC LIMIT $1 OFFSET $2
        """,
        max(1, min(int(limit), 100)), max(0, int(offset)),
    )
    return [dict(row) for row in rows]


async def get_access(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            creator_id,

            role,

            active

        FROM access_users

        WHERE telegram_id=$1

        """,

        telegram_id,

    )





async def get_tweet_by_id(

    tweet_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id=$1

        """,

        str(

            tweet_id

        ),

    )





async def get_tweets_by_ids(

    tweet_ids: list[str],

):

    """

    Bulk tweet-cache lookup for batch Noyra requests.

    Returns {tweet_id: asyncpg.Record}.

    """

    ids = list(

        dict.fromkeys(

            str(item)

            for item in tweet_ids

            if str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM stream_tweets

        WHERE tweet_id = ANY($1::text[])

        """,

        ids,

    )



    return {

        str(

            row["tweet_id"]

        ): row

        for row in rows

    }





async def get_tweet_by_quest(

    quest_code: str | int,

):

    normalized = norm_quest_code(

        quest_code

    )



    mapped = await pool().fetchrow(

        """

        SELECT

            st.tweet_id,

            st.tweet_url,

            st.tweet_text,

            st.client_id,

            st.client_x_user_id,

            st.client_username,

            qtm.quest_code AS quest_code,

            st.source,

            st.created_at,

            st.received_at

        FROM quest_tweet_mappings AS qtm

        JOIN stream_tweets AS st

          ON st.tweet_id=qtm.tweet_id

        WHERE qtm.quest_code=$1

        LIMIT 1

        """,

        normalized,

    )



    if mapped:

        return mapped



    # Backward-compatible fallback for records created before the dedicated

    # quest mapping table existed.

    return await pool().fetchrow(

        """

        SELECT *

        FROM stream_tweets

        WHERE quest_code=$1

        """,

        normalized,

    )





async def get_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )





async def get_active_client_by_id(

    client_id: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE client_id=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        str(

            client_id

        ),

    )





async def get_active_clients_by_ids(

    client_ids: list[str],

):

    ids = list(

        dict.fromkeys(

            str(item)

            for item in client_ids

            if item is not None

            and str(

                item

            ).strip()

        )

    )



    if not ids:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE client_id = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        ids,

    )



    return {

        str(

            row["client_id"]

        ): row

        for row in rows

    }





async def get_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

        """,

        norm_username(

            username

        ),

    )





async def get_active_client_by_username(

    username: str,

):

    return await pool().fetchrow(

        """

        SELECT *

        FROM clients

        WHERE username_norm=$1

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        norm_username(

            username

        ),

    )





async def get_active_clients_by_usernames(

    usernames: list[str],

):

    normalized = list(

        dict.fromkeys(

            norm_username(

                item

            )

            for item in usernames

            if (

                item

                and item.strip()

            )

        )

    )



    if not normalized:

        return {}



    rows = await pool().fetch(

        """

        SELECT *

        FROM clients

        WHERE username_norm = ANY($1::text[])

          AND active=TRUE

          AND reply_bot_enabled=TRUE

        """,

        normalized,

    )



    return {

        str(

            row["username_norm"]

        ): row

        for row in rows

    }





async def save_fallback_tweet(

    tweet_id: str,

    tweet_url: str,

    tweet_text: str,

    username: str,

    client_id: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

        """,

        str(

            tweet_id

        ),

        tweet_url,

        tweet_text,

        (

            str(

                client_id

            )

            if client_id is not None

            else None

        ),

        username,

    )





async def save_fallback_tweets(

    items: list[dict],

) -> None:

    """

    Bulk-save TwitterAPI.io fallback results in one acquired DB connection.

    """

    if not items:

        return



    records = [

        (

            str(

                item["tweet_id"]

            ),

            str(

                item["tweet_url"]

            ),

            str(

                item["tweet_text"]

            ),

            (

                str(

                    item["client_id"]

                )

                if item.get(

                    "client_id"

                ) is not None

                else None

            ),

            str(

                item["username"]

            ),

        )

        for item in items

    ]



    sql = """

        INSERT INTO stream_tweets(

            tweet_id,

            tweet_url,

            tweet_text,

            client_id,

            client_username,

            source

        )

        VALUES($1,$2,$3,$4,$5,'twitterapi')



        ON CONFLICT(tweet_id) DO UPDATE SET

            tweet_url=EXCLUDED.tweet_url,

            tweet_text=EXCLUDED.tweet_text,

            client_id=COALESCE(

                EXCLUDED.client_id,

                stream_tweets.client_id

            ),

            client_username=EXCLUDED.client_username,

            received_at=NOW()

    """



    async with pool().acquire() as conn:

        async with conn.transaction():

            await conn.executemany(

                sql,

                records,

            )





async def get_previous_replies(

    tweet_id: str,

    limit: int = 250,

) -> list[str]:

    delivered = await pool().fetch(

        """

        SELECT reply_text AS text, created_at

        FROM delivered_replies

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    attempts = await pool().fetch(

        """

        SELECT candidate_text AS text, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    combined = [

        (

            row["created_at"],

            row["text"],

        )

        for row in [

            *delivered,

            *attempts,

        ]

        if row["text"]

    ]



    combined.sort(

        key=lambda item: item[0],

        reverse=True,

    )



    seen: set[

        str

    ] = set()



    output: list[

        str

    ] = []



    for _, value in combined:

        clean = str(

            value

        ).strip()



        if not clean:

            continue



        key = clean.lower()



        if key in seen:

            continue



        seen.add(

            key

        )



        output.append(

            clean

        )



        if len(

            output

        ) >= limit:

            break



    return output





async def get_used_angles(

    tweet_id: str,

    limit: int = 100,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT angle, created_at

        FROM generation_attempts

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY created_at DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    if rows:

        return [

            str(

                row["angle"]

            )

            for row in rows

            if row["angle"]

        ]



    delivered = await pool().fetch(

        """

        SELECT angle

        FROM delivered_replies

        WHERE tweet_id=$1

          AND angle IS NOT NULL

        ORDER BY id DESC

        LIMIT $2

        """,

        tweet_id,

        limit,

    )



    return [

        str(

            row["angle"]

        )

        for row in delivered

        if row["angle"]

    ]





async def get_recent_creator_replies(

    telegram_id: int,

    limit: int = 20,

) -> list[str]:

    rows = await pool().fetch(

        """

        SELECT reply_text

        FROM delivered_replies

        WHERE telegram_id=$1

        ORDER BY id DESC

        LIMIT $2

        """,

        telegram_id,

        limit,

    )



    return [

        row[

            "reply_text"

        ]

        for row in rows

    ]





async def get_client_policy(

    client_id: str | None,

) -> dict:

    if not client_id:

        return {}



    row = await pool().fetchrow(

        """

        SELECT policy_json

        FROM clients

        WHERE client_id=$1

        """,

        str(

            client_id

        ),

    )



    if not row:

        return {}



    value = row["policy_json"]



    if value is None:

        return {}



    if isinstance(

        value,

        dict,

    ):

        return value



    if isinstance(

        value,

        str,

    ):

        try:

            decoded = json.loads(

                value

            )

        except (

            json.JSONDecodeError,

            TypeError,

        ):

            return {}



        return (

            decoded

            if isinstance(

                decoded,

                dict,

            )

            else {}

        )



    try:

        return dict(

            value

        )

    except (

        TypeError,

        ValueError,

    ):

        return {}





async def save_attempt(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    provider: str,

    model: str | None,

    angle: str,

    candidate_text: str,

    normalized_hash: str,

    accepted: bool,

    reject_reason: str | None,

    judge_json: dict | None,

):

    await pool().execute(

        """

        INSERT INTO generation_attempts(

            request_id,

            telegram_id,

            tweet_id,

            provider,

            model,

            angle,

            candidate_text,

            normalized_hash,

            accepted,

            reject_reason,

            judge_json

        )

        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)

        """,

        request_id,

        telegram_id,

        tweet_id,

        provider,

        model,

        angle,

        candidate_text,

        normalized_hash,

        accepted,

        reject_reason,

        (

            json.dumps(

                judge_json

            )

            if judge_json is not None

            else None

        ),

    )





async def save_delivered(

    request_id: str,

    telegram_id: int,

    tweet_id: str,

    reply_text: str,

    normalized_hash: str,

    angle: str,

    provider: str,

):

    await pool().execute(

        """

        INSERT INTO delivered_replies(

            request_id,

            telegram_id,

            tweet_id,

            reply_text,

            normalized_hash,

            angle,

            provider

        )

        VALUES($1,$2,$3,$4,$5,$6,$7)

        """,

        request_id,

        telegram_id,

        tweet_id,

        reply_text,

        normalized_hash,

        angle,

        provider,

    )





async def get_creator_daily_delivered_count(

    telegram_id: int,

) -> int:

    """

    Count replies successfully delivered to this creator during the current

    UTC day. Failed attempts do not count because they never enter

    delivered_replies.

    """

    value = await pool().fetchval(

        """

        SELECT COUNT(*)

        FROM delivered_replies

        WHERE telegram_id=$1

          AND created_at >= date_trunc(

              'day',

              NOW()

          )

          AND created_at < (

              date_trunc(

                  'day',

                  NOW()

              )

              + INTERVAL '1 day'

          )

        """,

        int(

            telegram_id

        ),

    )



    return int(

        value

        or 0

    )





async def get_beta_daily_generation_limit() -> int:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key='beta_daily_generation_limit'"
    )
    if not row:
        return 20
    try:
        value = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return 20
    return max(1, min(value, 1000))


async def set_beta_daily_generation_limit(limit: int) -> None:
    clean_limit = int(limit)
    if clean_limit < 1 or clean_limit > 1000:
        raise ValueError("Beta daily generation limit must be between 1 and 1000")
    await pool().execute(
        """
        INSERT INTO bot_settings(key, value, updated_at)
        VALUES('beta_daily_generation_limit', $1, NOW())
        ON CONFLICT(key) DO UPDATE SET
            value=EXCLUDED.value,
            updated_at=NOW()
        """,
        str(clean_limit),
    )


async def get_creator_external_daily_limit() -> int:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_daily_limit'

        """

    )



    if not row:

        return 100



    try:

        value = int(

            str(

                row["value"]

            ).strip()

        )

    except (

        TypeError,

        ValueError,

    ):

        return 100



    return max(

        1,

        value,

    )





async def set_creator_external_daily_limit(

    limit: int,

) -> None:

    clean_limit = int(

        limit

    )



    if clean_limit < 1:

        raise ValueError(

            "Creator daily limit must be at least 1"

        )



    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_daily_limit',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        str(

            clean_limit

        ),

    )





async def get_creator_external_replies_allowed() -> bool:

    row = await pool().fetchrow(

        """

        SELECT value

        FROM bot_settings

        WHERE key='creator_external_replies'

        """

    )



    if not row:

        return False



    return (

        str(

            row["value"]

        )

        .strip()

        .lower()

        in {

            "1",

            "true",

            "yes",

            "on",

        }

    )





async def set_creator_external_replies_allowed(

    enabled: bool,

) -> None:

    await pool().execute(

        """

        INSERT INTO bot_settings(

            key,

            value,

            updated_at

        )

        VALUES(

            'creator_external_replies',

            $1,

            NOW()

        )

        ON CONFLICT(key) DO UPDATE SET

            value=EXCLUDED.value,

            updated_at=NOW()

        """,

        "true" if enabled else "false",

    )





REPLY_STYLE_OPTIONS = {
    "balanced",
    "standard",
    "detailed",
}


async def get_creator_reply_style(
    telegram_id: int,
) -> str:
    row = await pool().fetchrow(
        """
        SELECT style_json
        FROM creator_profiles
        WHERE telegram_id=$1
        """,
        int(
            telegram_id
        ),
    )

    if not row:
        return "balanced"

    value = row["style_json"]

    if value is None:
        return "balanced"

    if isinstance(
        value,
        str,
    ):
        try:
            value = json.loads(
                value
            )
        except (
            TypeError,
            json.JSONDecodeError,
        ):
            return "balanced"

    if not isinstance(
        value,
        dict,
    ):
        try:
            value = dict(
                value
            )
        except (
            TypeError,
            ValueError,
        ):
            return "balanced"

    mode = str(
        value.get(
            "reply_style",
            "balanced",
        )
        or "balanced"
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        return "balanced"

    return mode


async def set_creator_reply_style(
    telegram_id: int,
    reply_style: str,
) -> None:
    mode = (
        reply_style
        or ""
    ).strip().lower()

    if mode not in REPLY_STYLE_OPTIONS:
        raise ValueError(
            "Invalid reply style"
        )

    await pool().execute(
        """
        INSERT INTO creator_profiles(
            telegram_id,
            style_json,
            updated_at
        )
        VALUES(
            $1,
            jsonb_build_object(
                'reply_style',
                $2::text
            ),
            NOW()
        )
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(
                creator_profiles.style_json,
                '{}'::jsonb
            ) || jsonb_build_object(
                'reply_style',
                $2::text
            ),
            updated_at=NOW()
        """,
        int(
            telegram_id
        ),
        mode,
    )


async def get_creator_custom_prompt(telegram_id: int) -> str:
    value = await pool().fetchval(
        "SELECT style_json->>'custom_prompt' FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    return str(value or "").strip()


async def set_creator_custom_prompt(telegram_id: int, prompt: str) -> None:
    clean = str(prompt or "").strip()
    if len(clean) > 1200:
        raise ValueError("Custom prompt cannot exceed 1,200 characters.")
    await pool().execute(
        """
        INSERT INTO creator_profiles(telegram_id, style_json, updated_at)
        VALUES($1, jsonb_build_object('custom_prompt', $2::text), NOW())
        ON CONFLICT(telegram_id) DO UPDATE SET
            style_json=COALESCE(creator_profiles.style_json, '{}'::jsonb)
                || jsonb_build_object('custom_prompt', $2::text),
            updated_at=NOW()
        """,
        int(telegram_id), clean,
    )


async def get_user_delivered_replies(telegram_id: int, tweet_ids: list[str]) -> list[dict]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return []
    rows = await pool().fetch(
        """
        SELECT DISTINCT ON (tweet_id) tweet_id, reply_text, created_at
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        ORDER BY tweet_id, created_at DESC, id DESC
        """,
        int(telegram_id), ids,
    )
    return [dict(row) for row in rows]


async def get_user_delivered_tweet_ids(
    telegram_id: int,
    tweet_ids: list[str],
) -> set[str]:
    ids = list(dict.fromkeys(str(value).strip() for value in tweet_ids if str(value).strip()))
    if not ids:
        return set()
    rows = await pool().fetch(
        """
        SELECT DISTINCT tweet_id
        FROM delivered_replies
        WHERE telegram_id=$1 AND tweet_id=ANY($2::text[])
        """,
        int(telegram_id),
        ids,
    )
    return {str(row["tweet_id"]) for row in rows}


async def get_link_review_timeout(telegram_id: int) -> int:
    # Keep duplicate/reused-link review actions available long enough for users
    # to inspect a batch and choose an action without rushing.
    return 30


async def set_link_review_timeout(telegram_id: int, minutes: int) -> None:
    # Review expiry is intentionally fixed so stale account preferences cannot
    # silently shorten a user's action window.
    if int(minutes) != 30:
        raise ValueError("Link review expiry is fixed at 30 minutes.")


async def upsert_telegram_profile(

    telegram_id: int,

    *,

    display_name: str | None,

    username: str | None,

) -> None:

    await pool().execute(

        """

        INSERT INTO telegram_profiles(

            telegram_id,

            display_name,

            username,

            first_seen_at,

            last_active_at,

            updated_at

        )

        VALUES($1,$2,$3,NOW(),NOW(),NOW())

        ON CONFLICT(telegram_id) DO UPDATE SET

            display_name=COALESCE(

                NULLIF(EXCLUDED.display_name, ''),

                telegram_profiles.display_name

            ),

            username=COALESCE(

                NULLIF(EXCLUDED.username, ''),

                telegram_profiles.username

            ),

            last_active_at=NOW(),

            updated_at=NOW()

        """,

        int(telegram_id),

        (

            str(display_name).strip()

            if display_name

            else None

        ),

        (

            str(username).strip().lstrip("@")

            if username

            else None

        ),

    )





async def get_telegram_profile(

    telegram_id: int,

):

    return await pool().fetchrow(

        """

        SELECT

            telegram_id,

            display_name,

            username

        FROM telegram_profiles

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )





async def is_reply_admin(

    telegram_id: int,

) -> bool:

    row = await pool().fetchrow(

        """

        SELECT active

        FROM reply_admins

        WHERE telegram_id=$1

        """,

        int(telegram_id),

    )



    return bool(

        row

        and row["active"]

    )





async def add_reply_admin(
    telegram_id: int,
    *,
    added_by: int,
) -> None:
    """Grant admin access and initialize the full 200-credit UTC allowance."""
    telegram_id = int(telegram_id)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO reply_admins(telegram_id,active,added_by,created_at,updated_at)
                VALUES($1,TRUE,$2,NOW(),NOW())
                ON CONFLICT(telegram_id) DO UPDATE SET
                    active=TRUE,
                    added_by=EXCLUDED.added_by,
                    updated_at=NOW()
                """,
                telegram_id, int(added_by),
            )
            await conn.execute(
                """
                INSERT INTO user_accounts(telegram_id,role,account_status)
                VALUES($1,'admin','active')
                ON CONFLICT(telegram_id) DO UPDATE SET
                    role=CASE WHEN user_accounts.role='super_admin' THEN 'super_admin' ELSE 'admin' END,
                    account_status='active',
                    updated_at=NOW()
                """,
                telegram_id,
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,200)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=200,
                    updated_at=NOW()
                """,
                telegram_id,
            )


async def demote_user_account_to_user(telegram_id: int) -> None:
    """Remove stale database admin roles without touching account history."""
    await pool().execute(
        """
        UPDATE user_accounts
        SET role='user', updated_at=NOW()
        WHERE telegram_id=$1 AND role='admin'
        """,
        int(telegram_id),
    )


async def remove_reply_admin(
    telegram_id: int,
) -> bool:
    """Revoke admin grants and atomically restore the ordinary user role."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            admin_result = await conn.execute(
                """
                UPDATE reply_admins
                SET active=FALSE, updated_at=NOW()
                WHERE telegram_id=$1 AND active=TRUE
                """,
                int(telegram_id),
            )
            legacy_result = await conn.execute(
                """
                UPDATE access_users
                SET role='creator', active=TRUE, updated_at=NOW()
                WHERE telegram_id=$1
                  AND role='admin'
                  AND active=TRUE
                """,
                int(telegram_id),
            )
            account_result = await conn.execute(
                """
                UPDATE user_accounts
                SET role='user', updated_at=NOW()
                WHERE telegram_id=$1 AND role='admin'
                """,
                int(telegram_id),
            )
            await conn.execute(
                """
                INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,5)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    allowance_date=EXCLUDED.allowance_date,
                    remaining=LEAST(daily_credit_allowances.remaining,5),
                    updated_at=NOW()
                """,
                int(telegram_id),
            )

    def _changed(result: str) -> bool:
        try:
            return int(str(result).split()[-1]) > 0
        except (TypeError, ValueError, IndexError):
            return False

    return any(_changed(result) for result in (
        admin_result,
        legacy_result,
        account_result,
    ))



async def list_reply_admin_records() -> list[dict]:

    rows = await pool().fetch(

        """

        WITH admin_ids AS (

            SELECT

                telegram_id,

                'reply_admin'::text AS source,

                'admin'::text AS role

            FROM reply_admins

            WHERE active=TRUE



            UNION ALL



            SELECT

                telegram_id,

                'production'::text AS source,

                role

            FROM access_users

            WHERE active=TRUE

              AND role IN ('admin', 'super_admin')

        ),

        ranked AS (

            SELECT

                telegram_id,

                role,

                source,

                ROW_NUMBER() OVER (

                    PARTITION BY telegram_id

                    ORDER BY

                        CASE

                            WHEN role='super_admin' THEN 0

                            WHEN source='reply_admin' THEN 1

                            ELSE 2

                        END

                ) AS rn

            FROM admin_ids

        )

        SELECT

            ranked.telegram_id,

            ranked.role,

            ranked.source,

            telegram_profiles.display_name,

            telegram_profiles.username

        FROM ranked

        LEFT JOIN telegram_profiles

          ON telegram_profiles.telegram_id=ranked.telegram_id

        WHERE ranked.rn=1

        ORDER BY

            CASE

                WHEN ranked.role='super_admin' THEN 0

                ELSE 1

            END,

            COALESCE(

                telegram_profiles.display_name,

                telegram_profiles.username,

                ranked.telegram_id::text

            )

        """

    )



    return [

        dict(row)

        for row in rows

    ]





async def get_user_daily_usage(*, page: int = 0, page_size: int = 15) -> list[dict]:
    """Return every Noyra account, including admins and Super Admins, ranked by delivered replies."""
    clean_page = max(0, int(page))
    clean_size = max(1, min(int(page_size), 50))
    rows = await pool().fetch(
        """
        WITH accounts AS (
            SELECT
                ua.telegram_id,
                ua.user_id,
                CASE
                    WHEN COALESCE(au.active,FALSE) AND au.role='super_admin' THEN 'super_admin'
                    WHEN COALESCE(ra.active,FALSE)
                      OR (COALESCE(au.active,FALSE) AND au.role='admin') THEN 'admin'
                    ELSE ua.role
                END AS role,
                ua.created_at
            FROM user_accounts ua
            LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
            LEFT JOIN access_users au ON au.telegram_id=ua.telegram_id
            UNION ALL
            SELECT ra.telegram_id, NULL::text, 'admin'::text, ra.created_at
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, NULL::text, 'super_admin'::text, au.updated_at
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        )
        SELECT a.telegram_id, a.user_id, a.role,
               COALESCE(NULLIF(BTRIM(tp.display_name), ''), 'Unnamed account') AS display_name,
               tp.username,
               COUNT(DISTINCT dr.tweet_id) FILTER (
                   WHERE dr.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                     AND dr.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
               )::BIGINT AS replies_today,
               COUNT(DISTINCT dr.tweet_id)::BIGINT AS replies_total
        FROM accounts a
        LEFT JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
        LEFT JOIN delivered_replies dr ON dr.telegram_id=a.telegram_id
        GROUP BY a.telegram_id, a.user_id, a.role, tp.display_name, tp.username, a.created_at
        ORDER BY replies_today DESC, replies_total DESC, a.created_at DESC
        LIMIT $1 OFFSET $2
        """,
        clean_size, clean_page * clean_size,
    )
    return [dict(row) for row in rows]


async def count_usage_eligible_users() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(*) FROM (
            SELECT telegram_id FROM user_accounts
            UNION
            SELECT telegram_id FROM reply_admins WHERE active=TRUE
            UNION
            SELECT telegram_id FROM access_users WHERE active=TRUE AND role='super_admin'
        ) accounts
        """
    )
    return int(value or 0)


async def get_total_user_replies_today() -> int:
    value = await pool().fetchval(
        """
        SELECT COUNT(DISTINCT tweet_id)
        FROM delivered_replies
        WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
          AND created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
        """
    )
    return int(value or 0)


async def get_reply_bot_analytics() -> dict:
    """Return deduplicated account and UTC-consistent delivery analytics."""
    row = await pool().fetchrow(
        """
        WITH bounds AS (
            SELECT
                (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') AS today_start,
                ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC') AS tomorrow_start,
                NOW() - INTERVAL '7 days' AS seven_days_ago,
                NOW() - INTERVAL '30 days' AS thirty_days_ago,
                NOW() AS current_time
        ),
        account_rows AS (
            SELECT
                ua.telegram_id,
                ua.created_at,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='super_admin'
                    ) THEN 'super_admin'
                    WHEN EXISTS (
                        SELECT 1 FROM reply_admins ra
                        WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                    ) OR EXISTS (
                        SELECT 1 FROM access_users au
                        WHERE au.telegram_id=ua.telegram_id
                          AND au.active=TRUE AND au.role='admin'
                    ) THEN 'admin'
                    ELSE ua.role
                END AS role
            FROM user_accounts ua
            UNION ALL
            SELECT ra.telegram_id, ra.created_at, 'admin'::text
            FROM reply_admins ra
            WHERE ra.active=TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=ra.telegram_id
              )
            UNION ALL
            SELECT au.telegram_id, au.updated_at, 'super_admin'::text
            FROM access_users au
            WHERE au.active=TRUE AND au.role='super_admin'
              AND NOT EXISTS (
                  SELECT 1 FROM user_accounts ua WHERE ua.telegram_id=au.telegram_id
              )
        ),
        accounts AS (
            SELECT
                telegram_id,
                MIN(created_at) AS created_at,
                CASE
                    WHEN BOOL_OR(role='super_admin') THEN 'super_admin'
                    WHEN BOOL_OR(role='admin') THEN 'admin'
                    ELSE 'user'
                END AS role
            FROM account_rows
            GROUP BY telegram_id
        )
        SELECT
            (SELECT COUNT(*) FROM accounts)::BIGINT AS total_users,
            (SELECT COUNT(*) FROM accounts WHERE role='admin')::BIGINT AS total_admins,
            (SELECT COUNT(*) FROM accounts WHERE role='super_admin')::BIGINT AS total_super_admins,
            (SELECT COUNT(*) FROM accounts, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS new_users_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.today_start
               AND tp.last_active_at < bounds.tomorrow_start)::BIGINT AS active_today,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.seven_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_7d,
            (SELECT COUNT(DISTINCT a.telegram_id)
             FROM accounts a
             JOIN telegram_profiles tp ON tp.telegram_id=a.telegram_id
             CROSS JOIN bounds
             WHERE tp.last_active_at >= bounds.thirty_days_ago
               AND tp.last_active_at <= bounds.current_time)::BIGINT AS active_30d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS successful_replies_today,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_7d,
            (SELECT COUNT(*) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS successful_replies_30d,
            (SELECT COUNT(*) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS successful_replies_total,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.today_start
               AND created_at < bounds.tomorrow_start)::BIGINT AS replies_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.seven_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_7d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies, bounds
             WHERE created_at >= bounds.thirty_days_ago
               AND created_at <= bounds.current_time)::BIGINT AS replies_30d,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS replies_total,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS generators_today,
            (SELECT COUNT(*) FROM (
                SELECT dr.telegram_id, dr.tweet_id
                FROM delivered_replies dr, bounds
                WHERE dr.created_at >= bounds.today_start
                  AND dr.created_at < bounds.tomorrow_start
                GROUP BY dr.telegram_id, dr.tweet_id
            ) account_tweets)::BIGINT AS account_tweets_today,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.seven_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_7d,
            (SELECT COUNT(DISTINCT dr.telegram_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.thirty_days_ago
               AND dr.created_at <= bounds.current_time)::BIGINT AS generators_30d,
            (SELECT COUNT(DISTINCT dr.tweet_id) FROM delivered_replies dr, bounds
             WHERE dr.created_at >= bounds.today_start
               AND dr.created_at < bounds.tomorrow_start)::BIGINT AS tweets_today,
            (SELECT COUNT(DISTINCT tweet_id) FROM delivered_replies
             WHERE created_at <= NOW())::BIGINT AS tweets_total
        """
    )
    keys = (
        "total_users", "total_admins", "total_super_admins", "new_users_today",
        "active_today", "active_7d", "active_30d", "successful_replies_today", "successful_replies_7d",
        "successful_replies_30d", "successful_replies_total", "replies_today", "replies_7d",
        "replies_30d", "replies_total", "generators_today", "account_tweets_today", "generators_7d",
        "generators_30d", "tweets_today", "tweets_total",
    )
    return {key: int(row[key] or 0) for key in keys}


async def bot_status_counts() -> dict:
    row = await pool().fetchrow(
        """
        SELECT
            (
                SELECT COUNT(*) FROM user_accounts
                WHERE account_status='active' AND role='user'
            ) AS active_users,
            (
                SELECT COUNT(*) FROM reply_admins WHERE active=TRUE
            ) AS reply_admins
        """
    )
    return {
        "active_users": int(row["active_users"] if row else 0),
        "reply_admins": int(row["reply_admins"] if row else 0),
    }



async def list_broadcast_recipients() -> list[int]:
    rows = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE role='user' AND account_status='active' ORDER BY telegram_id"
    )
    return [int(row["telegram_id"]) for row in rows]


async def count_broadcast_recipients() -> int:
    row = await pool().fetchrow(
        "SELECT COUNT(*) AS total FROM user_accounts WHERE role='user' AND account_status='active'"
    )
    return int(row["total"] if row else 0)


# Noyra credit wallet and immutable ledger.
async def _ensure_daily_allowance(conn, telegram_id: int) -> None:
    role = await conn.fetchval(
        """
        SELECT CASE
            WHEN EXISTS(SELECT 1 FROM reply_admins WHERE telegram_id=$1 AND active=TRUE)
              OR EXISTS(SELECT 1 FROM access_users WHERE telegram_id=$1 AND active=TRUE AND role='admin')
              OR EXISTS(SELECT 1 FROM user_accounts WHERE telegram_id=$1 AND role='admin')
                THEN 'admin'
            ELSE COALESCE((SELECT role FROM user_accounts WHERE telegram_id=$1),'user')
        END
        """,
        int(telegram_id),
    )
    subscription_allowance = await conn.fetchval(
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
    # Insider access is a separate privilege and does not grant a paid daily quota.
    allowance = 100 if role == "admin" else (
        int(subscription_allowance) if subscription_allowance is not None else 5
    )
    await conn.execute(
        """
        INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
        VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
        ON CONFLICT(telegram_id) DO UPDATE SET
            allowance_date=EXCLUDED.allowance_date,
            remaining=EXCLUDED.remaining,
            updated_at=NOW()
        WHERE daily_credit_allowances.allowance_date <> EXCLUDED.allowance_date
        """,
        int(telegram_id), allowance,
    )

    # Reconcile quota changes (subscription activation/expiry) without erasing usage.
    await conn.execute(
        """UPDATE daily_credit_allowances AS d
           SET remaining=GREATEST(0,$2-COALESCE((
             SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
             FROM credit_ledger cl
             WHERE cl.telegram_id=$1 AND cl.entry_type='debit'
               AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
               AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
           ),0)),updated_at=NOW()
           WHERE d.telegram_id=$1 AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date""",
        int(telegram_id), allowance,
    )

    # Reconcile today's admin balance against actual daily debits
    # so the 100-credit allowance is correct without erasing prior usage.
    if role == "admin":
        await conn.execute(
            """
            UPDATE daily_credit_allowances AS d
            SET remaining=GREATEST(
                    0,
                    100 - COALESCE((
                        SELECT SUM(COALESCE((cl.metadata->>'daily_credits_used')::int,0))
                        FROM credit_ledger AS cl
                        WHERE cl.telegram_id=$1
                          AND cl.entry_type='debit'
                          AND cl.created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                          AND cl.created_at < ((date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day') AT TIME ZONE 'UTC')
                    ),0)
                ),
                updated_at=NOW()
            WHERE d.telegram_id=$1
              AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
            """,
            int(telegram_id),
        )


async def _reconcile_purchased_balance(conn, telegram_id: int) -> None:
    """Rebuild remaining P•C from the migration baseline, payment evidence, and paid debits."""
    # Lock the wallet before taking the ledger snapshot. Without this separate
    # statement, a concurrent reconciliation can wait behind a purchase and
    # then overwrite its debit using a snapshot taken before that debit committed.
    await conn.fetchval(
        "SELECT telegram_id FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
        int(telegram_id),
    )
    await conn.execute(
        """WITH paid_evidence AS (
               SELECT
                   a.telegram_id,
                   COALESCE(a.paid_after,0) AS paid_baseline,
                   COALESCE((
                       SELECT SUM(CASE
                           WHEN cl.reference LIKE 'gift-reverse:%'
                               THEN GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_restored')::BIGINT,0))
                           ELSE cl.amount
                       END)
                       FROM credit_ledger cl
                       WHERE cl.telegram_id=a.telegram_id
                         AND cl.created_at>a.migrated_at
                         AND cl.entry_type='credit' AND cl.amount>0
                         AND (
                             cl.metadata->>'source'='admin_purchase'
                             OR cl.reference LIKE 'gift-claim:%'
                             OR cl.reference LIKE 'gift-reverse:%'
                             OR cl.metadata->>'source' IN (
                                 'x_views_refund','x_bookmarks_refund',
                                 'x_repost_refund','x_likes_refund'
                             )
                         )
                   ),0) AS other_paid_credits,
                   COALESCE((
                       SELECT SUM(cl.amount)
                       FROM credit_ledger cl
                       WHERE cl.telegram_id=a.telegram_id
                         AND cl.created_at>a.migrated_at
                         AND cl.entry_type='credit' AND cl.amount>0
                         AND cl.reference LIKE 'payment:%'
                   ),0) AS ledger_payment_credits,
                   COALESCE((
                       SELECT SUM(GREATEST(0,p.credited_credits))
                       FROM payments p
                       WHERE p.telegram_id=a.telegram_id
                         AND p.status IN ('verified','sweep_pending','sweeping','swept')
                         AND p.created_at>a.migrated_at
                   ),0)
                   + COALESCE((
                       SELECT SUM(GREATEST(0,pt.credits))
                       FROM paystack_transactions pt
                       WHERE pt.telegram_id=a.telegram_id
                         AND pt.purpose='credits' AND pt.status='paid'
                         AND COALESCE(pt.paid_at,pt.created_at)>a.migrated_at
                   ),0)
                   + COALESCE((
                       SELECT SUM(GREATEST(0,ve.credited_credits))
                       FROM volboo_payment_events ve
                       WHERE ve.telegram_id=a.telegram_id
                         AND ve.status='processed'
                         AND COALESCE(ve.processed_at,ve.received_at)>a.migrated_at
                   ),0) AS external_payment_credits,
                   COALESCE((
                       SELECT SUM(CASE
                           WHEN cl.entry_type<>'debit' OR cl.amount>=0 THEN 0
                           WHEN cl.metadata->>'source' IN (
                               'admin_transferability_adjustment',
                               'signup_trial_expiry',
                               'legacy_bonus_expiry'
                           ) THEN 0
                           WHEN cl.metadata ? 'purchased_credits_used'
                               THEN -GREATEST(0,COALESCE((cl.metadata->>'purchased_credits_used')::BIGINT,0))
                           WHEN cl.metadata ? 'daily_credits_used'
                                OR cl.metadata ? 'trial_credits_used'
                               THEN LEAST(
                                   0,
                                   cl.amount
                                   + COALESCE((cl.metadata->>'daily_credits_used')::BIGINT,0)
                                   + COALESCE((cl.metadata->>'trial_credits_used')::BIGINT,0)
                               )
                           ELSE cl.amount
                       END)
                       FROM credit_ledger cl
                       WHERE cl.telegram_id=a.telegram_id
                         AND cl.created_at>a.migrated_at
                   ),0) AS paid_debit_delta
               FROM credit_pool_migration_audit a
               WHERE a.telegram_id=$1
           ),
           paid_pool AS (
               SELECT telegram_id,
                      GREATEST(
                          0,
                          paid_baseline + other_paid_credits
                          + GREATEST(ledger_payment_credits,external_payment_credits)
                          + paid_debit_delta
                      ) AS paid_balance
               FROM paid_evidence
           )
           UPDATE credit_accounts ca
           SET purchased_balance=LEAST(
                   GREATEST(COALESCE(ca.balance,0),0),
                   GREATEST(0,COALESCE(pp.paid_balance,ca.purchased_balance,0))
               ),
               giftable_balance=LEAST(
                   GREATEST(COALESCE(ca.giftable_balance,0),0),
                   LEAST(
                       GREATEST(COALESCE(ca.balance,0),0),
                       GREATEST(0,COALESCE(pp.paid_balance,ca.purchased_balance,0))
                   )
               ),
               updated_at=NOW()
           FROM paid_pool pp
           WHERE ca.telegram_id=$1 AND pp.telegram_id=ca.telegram_id""",
        int(telegram_id),
    )

async def get_credit_balances(telegram_id: int) -> dict[str, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_daily_allowance(conn, telegram_id)
            await _reconcile_purchased_balance(conn, telegram_id)
            row = await conn.fetchrow(
                """
                SELECT COALESCE(c.balance,0) AS purchased,
                       LEAST(GREATEST(COALESCE(c.purchased_balance,0),0),GREATEST(COALESCE(c.balance,0),0)) AS purchase_eligible,
                       COALESCE(t.balance,0) AS trial,
                       COALESCE(d.remaining,CASE WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                           THEN 200 ELSE 5 END) AS daily,
                       CASE
                         WHEN u.role='admin'
                           OR EXISTS(SELECT 1 FROM reply_admins ra WHERE ra.telegram_id=u.telegram_id AND ra.active=TRUE)
                           OR EXISTS(SELECT 1 FROM access_users au WHERE au.telegram_id=u.telegram_id AND au.active=TRUE AND au.role='admin')
                         THEN 100
                         WHEN EXISTS(SELECT 1 FROM user_subscriptions us
                           WHERE us.telegram_id=u.telegram_id AND us.status='active' AND us.expires_at>NOW())
                         THEN LEAST(1000,COALESCE((
                             SELECT CASE
                                      WHEN us.pending_daily_allowance IS NOT NULL
                                       AND us.pending_daily_allowance_date <= (NOW() AT TIME ZONE 'UTC')::date
                                      THEN us.pending_daily_allowance
                                      ELSE us.daily_allowance
                                    END
                             FROM user_subscriptions us
                             WHERE us.telegram_id=u.telegram_id
                               AND us.status='active' AND us.expires_at>NOW()
                             ORDER BY us.expires_at DESC LIMIT 1
                         ),5))
                         ELSE 5
                       END AS daily_limit,
                       FALSE AS unlimited
                FROM user_accounts u
                LEFT JOIN credit_accounts c ON c.telegram_id=u.telegram_id
                LEFT JOIN trial_credit_accounts t ON t.telegram_id=u.telegram_id AND t.expires_at>NOW()
                LEFT JOIN daily_credit_allowances d ON d.telegram_id=u.telegram_id
                WHERE u.telegram_id=$1
                """,
                int(telegram_id),
            )
    persistent = int(row["purchased"]) if row else 0
    paid = int(row["purchase_eligible"]) if row else 0
    trial = max(0, int(row["trial"]) if row else 0)
    daily_limit = int(row["daily_limit"]) if row else 5
    daily = min(max(0, int(row["daily"]) if row else 0), daily_limit)
    return {"daily": daily, "daily_limit": daily_limit,
            "purchased": persistent, "paid": paid, "trial": trial,
            "bonus": max(0, persistent - paid),
            "purchase_eligible": paid,
            "total": daily + persistent + trial, "unlimited": False}


async def get_credit_balance(telegram_id: int) -> int:
    balances = await get_credit_balances(telegram_id)
    return int(balances["total"])


async def add_credits(telegram_id: int, amount: int, *, reference: str,
                      description: str = "Credit purchase", metadata: dict | None = None) -> bool:
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                int(telegram_id), amount, str(reference), description, json.dumps(metadata or {}),
            )
            if not inserted:
                return False
            source = str((metadata or {}).get("source") or "").lower()
            # Admin-issued G•C gifts are permanently non-transferable; only paid purchases are giftable.
            transferable = (
                str(reference).startswith(("payment:", "gift-claim:", "gift-reverse:"))
                or source in {"admin_purchase", "x_views_refund"}
            )
            is_purchased_credit = is_purchased_credit_source(reference, source)
            await conn.execute(
                """INSERT INTO credit_accounts(
                       telegram_id,balance,purchased_balance,giftable_balance,updated_at
                   ) VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       purchased_balance=credit_accounts.purchased_balance+EXCLUDED.purchased_balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                int(telegram_id), amount, amount if is_purchased_credit else 0,
                amount if transferable else 0,
            )
    return True




async def adjust_nontransferable_credits(telegram_id: int, action: str, amount: int | None,
                                         *, admin_telegram_id: int) -> dict[str, int]:
    """Lock or unlock purchased credits for gifting without changing total balance."""
    action = str(action).lower()
    if action not in {"lock", "unlock"}:
        raise ValueError("Choose lock or unlock.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _reconcile_purchased_balance(conn, telegram_id)
            row = await conn.fetchrow(
                "SELECT balance,purchased_balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            balance = max(0, int(row["balance"])) if row else 0
            paid_balance = min(balance, max(0, int(row["purchased_balance"]))) if row else 0
            # Transferability is a subset of P•C, never the full mixed wallet.
            giftable = min(max(0, int(row["giftable_balance"])), paid_balance) if row else 0
            if action == "lock":
                locked = giftable if amount is None else min(int(amount), giftable)
                if amount is not None and int(amount) > giftable:
                    raise ValueError(f"Only {giftable:,} credits are currently transferable.")
                new_giftable = giftable - locked
            else:
                locked = paid_balance - giftable if amount is None else min(int(amount), paid_balance - giftable)
                if amount is not None and int(amount) > paid_balance - giftable:
                    raise ValueError(f"Only {paid_balance - giftable:,} P•C credits are currently locked.")
                new_giftable = giftable + locked
            if locked <= 0:
                raise ValueError("There are no credits available for this adjustment.")
            await conn.execute(
                "UPDATE credit_accounts SET giftable_balance=$2,updated_at=NOW() WHERE telegram_id=$1",
                int(telegram_id), new_giftable,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
                int(telegram_id), -locked if action == "lock" else locked,
                "debit" if action == "lock" else "credit",
                f"admin-credit-{action}:{uuid.uuid4().hex}",
                f"Admin {'locked' if action == 'lock' else 'unlocked'} transferable credits",
                json.dumps({"source": "admin_transferability_adjustment", "action": action, "amount": locked, "admin_telegram_id": int(admin_telegram_id)}),
            )
    return {"amount": locked, "balance": balance, "giftable_balance": new_giftable}


async def deduct_admin_credits(telegram_id: int, amount: int | None, *,
                               admin_telegram_id: int, credit_pool: str = "pc") -> dict[str, int | str]:
    """Deduct only the selected P•C or G•C pool, preserving the other pool."""
    credit_pool = str(credit_pool or "pc").strip().lower()
    if credit_pool not in {"pc", "gc"}:
        raise ValueError("Choose P•C or G•C.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            await _reconcile_purchased_balance(conn, telegram_id)
            row = await conn.fetchrow(
                "SELECT balance,purchased_balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            if not row:
                raise ValueError("User credit account was not found.")
            balance = max(0, int(row["balance"] or 0))
            purchased = min(balance, max(0, int(row["purchased_balance"] or 0)))
            giftable = min(purchased, max(0, int(row["giftable_balance"] or 0)))
            available = purchased if credit_pool == "pc" else balance - purchased
            pool_label = "P•C" if credit_pool == "pc" else "G•C"
            deducted = available if amount is None else int(amount)
            if deducted <= 0:
                raise ValueError(f"There are no {pool_label} credits to deduct.")
            if deducted > available:
                raise ValueError(f"User has only {available:,} {pool_label} credits.")

            new_balance = balance - deducted
            purchased_used = deducted if credit_pool == "pc" else 0
            if credit_pool == "pc":
                non_giftable_paid = max(0, purchased - giftable)
                giftable_removed = max(0, deducted - non_giftable_paid)
                new_giftable = max(0, giftable - giftable_removed)
            else:
                giftable_removed = 0
                new_giftable = giftable

            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=$2,
                       purchased_balance=GREATEST(0,COALESCE(purchased_balance,0)-$4),
                       giftable_balance=$3,
                       updated_at=NOW()
                   WHERE telegram_id=$1""",
                int(telegram_id), new_balance, new_giftable, purchased_used,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Admin credit deduction',$4::jsonb)""",
                int(telegram_id), -deducted, f"admin-credit-deduct:{uuid.uuid4().hex}",
                json.dumps({"source":"admin_adjustment","admin_telegram_id":int(admin_telegram_id),
                            "credit_pool":credit_pool,"purchased_credits_used":purchased_used,
                            "giftable_credits_removed":giftable_removed}),
            )
    return {"amount":deducted,"balance":new_balance,"giftable_balance":new_giftable,
            "purchased_balance":purchased-purchased_used,"credit_pool":credit_pool}

async def debit_credits(telegram_id: int, amount: int, *, reference: str,
                        description: str = "Successful reply generation") -> bool:
    """Spend reply-only daily allowance, then G•C, then P•C; X Views credits are separate."""
    amount = int(amount)
    if amount <= 0 or not reference:
        raise ValueError("A positive credit amount and unique reference are required.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            await _ensure_daily_allowance(conn, telegram_id)
            daily = await conn.fetchrow(
                "SELECT remaining FROM daily_credit_allowances WHERE telegram_id=$1 FOR UPDATE",
                int(telegram_id),
            )
            await _reconcile_purchased_balance(conn, telegram_id)
            account = await conn.fetchrow(
                """SELECT balance,purchased_balance,giftable_balance
                   FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE""",
                int(telegram_id),
            )
            allocation = allocate_reply_spend(
                amount=amount,
                daily_remaining=int(daily["remaining"]) if daily else 0,
                wallet_balance=int(account["balance"]) if account else 0,
                paid_balance=int(account["purchased_balance"]) if account else 0,
                giftable_balance=int(account["giftable_balance"]) if account else 0,
            )
            if allocation is None:
                return False
            daily_used = allocation["daily_credits_used"]
            persistent_needed = allocation["wallet_credits_used"]
            bonus_used = allocation["bonus_credits_used"]
            paid_used = allocation["purchased_credits_used"]
            giftable_used = allocation["giftable_credits_used"]

            prior = await conn.fetchrow(
                "SELECT telegram_id FROM credit_ledger WHERE reference=$1",
                str(reference),
            )
            if prior:
                return int(prior["telegram_id"]) == int(telegram_id)

            if daily_used:
                await conn.execute(
                    """UPDATE daily_credit_allowances
                       SET remaining=remaining-$2,updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), daily_used,
                )
            if persistent_needed:
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=balance-$2,
                           purchased_balance=GREATEST(0,COALESCE(purchased_balance,0)-$4),
                           giftable_balance=GREATEST(0,giftable_balance-$3),
                           updated_at=NOW()
                       WHERE telegram_id=$1""",
                    int(telegram_id), persistent_needed, giftable_used, paid_used,
                )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,$4,$5::jsonb)
                   ON CONFLICT(reference) DO NOTHING""",
                int(telegram_id), -amount, str(reference), description,
                json.dumps({
                    "source": "reply_generation",
                    "daily_credits_used": daily_used,
                    "bonus_credits_used": bonus_used,
                    "purchased_credits_used": paid_used,
                    "giftable_credits_used": giftable_used,
                }),
            )
    return True


def launch_reward_for_position(position: int) -> int:
    return 100 if int(position) > 0 else 0


async def register_user_onboarding(telegram_id: int, *, referrer_telegram_id: int | None = None) -> dict:
    """Register one new account, allocate launch reward and credit a valid referrer once."""
    telegram_id = int(telegram_id)
    referrer = int(referrer_telegram_id) if referrer_telegram_id else None
    if referrer == telegram_id:
        referrer = None

    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT referred_by,signup_bonus FROM user_onboarding WHERE telegram_id=$1 FOR UPDATE",
                telegram_id,
            )
            if existing:
                return {
                    "is_new": False,
                    "signup_bonus": int(existing["signup_bonus"] or 0),
                    "referrer_reward": 0,
                    "launch_position": None,
                }

            if referrer:
                if referrer in {int(x) for x in get_settings().super_admin_ids}:
                    await conn.execute(
                        """INSERT INTO user_accounts(telegram_id,role,account_status)
                           VALUES($1,'super_admin','active')
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET role='super_admin'
                           WHERE user_accounts.account_status='active'""",
                        referrer,
                    )
                valid = await conn.fetchrow(
                    """SELECT ua.telegram_id,
                              CASE WHEN COALESCE(ra.active,FALSE) THEN 'admin'
                                   ELSE ua.role END AS role
                       FROM user_accounts ua
                       LEFT JOIN reply_admins ra ON ra.telegram_id=ua.telegram_id
                       WHERE ua.telegram_id=$1 AND ua.account_status='active'
                         AND (ua.role IN ('user','admin','super_admin') OR ra.active=TRUE)""",
                    referrer,
                )
                if not valid:
                    referrer = None
                    referrer_role = None
                else:
                    referrer_role = str(valid["role"])
            else:
                referrer_role = None

            inserted = await conn.fetchrow(
                "INSERT INTO user_onboarding(telegram_id,referred_by) VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING RETURNING telegram_id",
                telegram_id, referrer,
            )
            if not inserted:
                return {"is_new": False, "signup_bonus": 0, "referrer_reward": 0, "launch_position": None}

            if referrer:
                commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       ) VALUES($1,$2,$3)
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer, telegram_id, commission_percent,
                )

            claim = await conn.fetchrow(
                "UPDATE launch_reward_state SET next_position=next_position+1 "
                "WHERE id=TRUE RETURNING next_position-1 AS position"
            )
            position = int(claim["position"])
            await conn.execute(
                "INSERT INTO launch_reward_claims(position,telegram_id) VALUES($1,$2)",
                position, telegram_id,
            )
            bonus = launch_reward_for_position(position)

            if bonus:
                await conn.execute(
                    "UPDATE user_onboarding SET signup_bonus=$2 WHERE telegram_id=$1",
                    telegram_id, bonus,
                )
                ref = f"launch-signup:{telegram_id}"
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, bonus, ref, f"Launch signup reward #{position}",
                    json.dumps({"launch_position": position}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, bonus,
                    )

            referrer_reward = 0
            referral_signup_bonus = 0
            if referrer and referrer_role in {"admin", "super_admin"}:
                referral_signup_bonus = 100
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'credit',$3,'Admin referral signup bonus',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    telegram_id, referral_signup_bonus, f"referral-signup-bonus:{telegram_id}",
                    json.dumps({"referrer_telegram_id": referrer, "referrer_role": referrer_role}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,$2)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        telegram_id, referral_signup_bonus,
                    )
            elif referrer and referrer_role == "user":
                credited = await conn.fetchrow(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,50,'credit',$2,'Referral signup reward',$3::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    referrer, f"referral-signup:{telegram_id}",
                    json.dumps({"referred_user_id": telegram_id}),
                )
                if credited:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance) VALUES($1,50)
                           ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        referrer,
                    )
                    referrer_reward = 50

    return {
        "is_new": True,
        "signup_bonus": bonus,
        "referral_signup_bonus": referral_signup_bonus,
        "referrer_reward": referrer_reward,
        "referrer_telegram_id": referrer,
        "referrer_role": referrer_role if referrer else None,
        "launch_position": position,
    }


async def get_super_admin_referral_overview(limit: int = 10, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM user_accounts WHERE role <> 'super_admin'")
        summary = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE referral_count > 0) AS referrers,
                      COALESCE(SUM(referral_count),0) AS total_referrals,
                      COALESCE(SUM(rewards),0) AS total_rewards
               FROM (
                   SELECT ua.telegram_id,
                          COUNT(uo.telegram_id) AS referral_count,
                          COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                    WHERE cl.telegram_id=ua.telegram_id
                                      AND cl.entry_type='credit'
                                      AND cl.reference LIKE 'referral-%'),0) AS rewards
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
                   WHERE ua.role <> 'super_admin'
                   GROUP BY ua.telegram_id
               ) referral_totals"""
        )
        rows = await conn.fetch(
            """SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      COUNT(uo.telegram_id) AS referrals,
                      COALESCE((SELECT SUM(cl.amount) FROM credit_ledger cl
                                WHERE cl.telegram_id=ua.telegram_id
                                  AND cl.entry_type='credit'
                                  AND cl.reference LIKE 'referral-%'),0) AS rewards
               FROM user_accounts ua
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               LEFT JOIN user_onboarding uo ON uo.referred_by=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               GROUP BY ua.telegram_id,ua.user_id,tp.display_name,tp.username
               ORDER BY referrals DESC,ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
    return {
        "total": int(total or 0),
        "referrers": int(summary["referrers"] or 0),
        "total_referrals": int(summary["total_referrals"] or 0),
        "total_rewards": int(summary["total_rewards"] or 0),
        "items": [dict(row) for row in rows],
    }


async def get_super_admin_credit_overview(limit: int = 5, offset: int = 0) -> dict:
    clean_limit = max(1, min(int(limit), 50))
    clean_offset = max(0, int(offset))
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """WITH account_limits AS (
                   SELECT ua.telegram_id,
                          CASE
                              WHEN ua.role='admin'
                                OR EXISTS(SELECT 1 FROM reply_admins ra
                                          WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                OR EXISTS(SELECT 1 FROM access_users au
                                          WHERE au.telegram_id=ua.telegram_id
                                            AND au.active=TRUE AND au.role='admin')
                              THEN 200
                              WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                          WHERE s.telegram_id=ua.telegram_id
                                            AND s.status='active' AND s.expires_at>NOW())
                              THEN 5
                               ELSE 5
                          END AS daily_limit,
                          EXISTS(SELECT 1 FROM user_subscriptions s
                                 WHERE s.telegram_id=ua.telegram_id
                                   AND s.status='active' AND s.expires_at>NOW()) AS has_subscription,
                          CASE WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                       WHERE s.telegram_id=ua.telegram_id
                                         AND s.status='active' AND s.expires_at>NOW())
                               THEN COALESCE((
                                   SELECT s.daily_allowance
                                   FROM user_subscriptions s
                                   WHERE s.telegram_id=ua.telegram_id
                                     AND s.status='active' AND s.expires_at>NOW()
                                   ORDER BY s.expires_at DESC LIMIT 1
                               ),500)
                               ELSE 0
                          END AS subscription_limit
                   FROM user_accounts ua
                   WHERE ua.role <> 'super_admin'
               ), wallet AS (
                   SELECT al.*,
                          GREATEST(COALESCE(c.balance,0),0) + GREATEST(COALESCE(t.balance,0),0) AS wallet_balance,
                          LEAST(GREATEST(COALESCE(c.purchased_balance,0),0),
                                GREATEST(COALESCE(c.balance,0),0)) AS paid,
                          CASE WHEN al.has_subscription
                               THEN LEAST(al.subscription_limit,
                                          GREATEST(COALESCE(d.remaining,al.subscription_limit),0))
                               ELSE 0 END AS subscription_remaining,
                          CASE WHEN al.has_subscription THEN 0
                               ELSE LEAST(al.daily_limit,
                                          GREATEST(COALESCE(d.remaining,al.daily_limit),0))
                          END AS daily
                   FROM account_limits al
                   LEFT JOIN credit_accounts c ON c.telegram_id=al.telegram_id
                   LEFT JOIN trial_credit_accounts t ON t.telegram_id=al.telegram_id AND t.expires_at>NOW()
                   LEFT JOIN daily_credit_allowances d
                     ON d.telegram_id=al.telegram_id
                    AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
               )
               SELECT ua.telegram_id,ua.user_id,tp.display_name,tp.username,
                      w.wallet_balance,w.paid,
                      GREATEST(w.wallet_balance-w.paid,0) AS bonus,
                      w.has_subscription,w.subscription_remaining,
                      CASE WHEN w.has_subscription THEN w.subscription_limit ELSE 0 END AS subscription_limit,
                      w.daily,w.daily_limit
               FROM user_accounts ua
               JOIN wallet w ON w.telegram_id=ua.telegram_id
               LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
               WHERE ua.role <> 'super_admin'
               ORDER BY (w.wallet_balance+w.subscription_remaining+w.daily) DESC,
                        ua.created_at DESC
               LIMIT $1 OFFSET $2""",
            clean_limit, clean_offset,
        )
        summary = await conn.fetchrow(
            """WITH account_limits AS (
                   SELECT ua.telegram_id,
                          CASE
                              WHEN ua.role='admin'
                                OR EXISTS(SELECT 1 FROM reply_admins ra
                                          WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE)
                                OR EXISTS(SELECT 1 FROM access_users au
                                          WHERE au.telegram_id=ua.telegram_id
                                            AND au.active=TRUE AND au.role='admin')
                              THEN 200
                              WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                          WHERE s.telegram_id=ua.telegram_id
                                            AND s.status='active' AND s.expires_at>NOW())
                              THEN 5
                               ELSE 5
                          END AS daily_limit,
                          EXISTS(SELECT 1 FROM user_subscriptions s
                                 WHERE s.telegram_id=ua.telegram_id
                                   AND s.status='active' AND s.expires_at>NOW()) AS has_subscription,
                          CASE WHEN EXISTS(SELECT 1 FROM user_subscriptions s
                                       WHERE s.telegram_id=ua.telegram_id
                                         AND s.status='active' AND s.expires_at>NOW())
                               THEN COALESCE((
                                   SELECT s.daily_allowance
                                   FROM user_subscriptions s
                                   WHERE s.telegram_id=ua.telegram_id
                                     AND s.status='active' AND s.expires_at>NOW()
                                   ORDER BY s.expires_at DESC LIMIT 1
                               ),500)
                               ELSE 0
                          END AS subscription_limit
                   FROM user_accounts ua
                   WHERE ua.role <> 'super_admin'
               ), wallet AS (
                   SELECT al.*,
                          GREATEST(COALESCE(c.balance,0),0) + GREATEST(COALESCE(t.balance,0),0) AS wallet_balance,
                          LEAST(GREATEST(COALESCE(c.purchased_balance,0),0),
                                GREATEST(COALESCE(c.balance,0),0)) AS paid,
                          CASE WHEN al.has_subscription
                               THEN LEAST(al.subscription_limit,
                                          GREATEST(COALESCE(d.remaining,al.subscription_limit),0))
                               ELSE 0 END AS subscription_remaining,
                          CASE WHEN al.has_subscription THEN 0
                               ELSE LEAST(al.daily_limit,
                                          GREATEST(COALESCE(d.remaining,al.daily_limit),0))
                          END AS daily
                   FROM account_limits al
                   LEFT JOIN credit_accounts c ON c.telegram_id=al.telegram_id
                   LEFT JOIN trial_credit_accounts t ON t.telegram_id=al.telegram_id AND t.expires_at>NOW()
                   LEFT JOIN daily_credit_allowances d
                     ON d.telegram_id=al.telegram_id
                    AND d.allowance_date=(NOW() AT TIME ZONE 'UTC')::date
               )
               SELECT COUNT(*) AS total,
                      COALESCE(SUM(w.wallet_balance),0) AS total_wallet,
                      COALESCE(SUM(w.paid),0) AS total_paid,
                      COALESCE(SUM(GREATEST(w.wallet_balance-w.paid,0)),0) AS total_bonus,
                      COALESCE(SUM(w.subscription_remaining),0) AS total_subscription,
                      COALESCE(SUM(w.daily),0) AS total_daily,
                      COALESCE(SUM(w.wallet_balance+w.subscription_remaining+w.daily),0) AS total_available
               FROM wallet w"""
        )
    return {
        "total": int(summary["total"] or 0),
        "total_wallet": int(summary["total_wallet"] or 0),
        "total_paid": int(summary["total_paid"] or 0),
        "total_bonus": int(summary["total_bonus"] or 0),
        "total_subscription": int(summary["total_subscription"] or 0),
        "total_daily": int(summary["total_daily"] or 0),
        "total_available": int(summary["total_available"] or 0),
        "items": [
            {
                **dict(row),
                "wallet_balance": int(row["wallet_balance"] or 0),
                "paid": int(row["paid"] or 0),
                "bonus": int(row["bonus"] or 0),
                "has_subscription": bool(row["has_subscription"]),
                "subscription_remaining": int(row["subscription_remaining"] or 0),
                "subscription_limit": int(row["subscription_limit"] or 0),
                "daily": int(row["daily"] or 0),
                "daily_limit": int(row["daily_limit"] or 5),
                # Bal is the persistent wallet only: P•C + G•C. Sub and Daily are separate allowances.
                "available": int(row["wallet_balance"] or 0),
            }
            for row in rows
        ],
    }


async def get_referral_stats(telegram_id: int) -> dict[str, int]:
    row = await pool().fetchrow(
        """
        SELECT
            (SELECT COUNT(*) FROM user_onboarding WHERE referred_by=$1) AS referrals,
            (SELECT COALESCE(SUM(amount),0) FROM credit_ledger
             WHERE telegram_id=$1 AND entry_type='credit'
               AND (reference LIKE 'referral-%' OR reference LIKE 'referral-purchase:%')) AS rewards,
            (SELECT COUNT(*) FROM user_onboarding uo
             JOIN user_accounts ua ON ua.telegram_id=uo.referred_by
             WHERE uo.referred_by=$1 AND ua.role='admin') AS admin_referrals
        """,
        int(telegram_id),
    )
    return {
        "referrals": int(row["referrals"] if row else 0),
        "rewards": int(row["rewards"] if row else 0),
    }


async def get_credit_ledger(telegram_id: int, limit: int = 10) -> list[dict]:
    rows = await pool().fetch(
        """SELECT amount,entry_type,reference,description,metadata,created_at
           FROM credit_ledger WHERE telegram_id=$1 ORDER BY id DESC LIMIT $2""",
        int(telegram_id), max(1, min(int(limit), 50)),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        entry["metadata"] = _decode_json_object(entry.get("metadata"))
        entries.append(entry)
    return entries


async def get_payment_mode() -> bool:
    row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
    return bool(row and str(row["value"]).lower() == "true")


async def set_payment_mode(enabled: bool) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        "true" if enabled else "false",
    )


async def get_giftable_balance(telegram_id: int) -> int:
    # Never expose transferable credits that exceed the user's actual purchased balance.
    row = await pool().fetchrow(
        """SELECT LEAST(GREATEST(COALESCE(giftable_balance,0),0),
                        GREATEST(COALESCE(purchased_balance,0),0)) AS giftable_balance
           FROM credit_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return int(row["giftable_balance"]) if row else 0


async def create_credit_gift(
    sender_telegram_id: int,
    recipient_telegram_id: int,
    amount: int,
    *,
    gift_id: str,
) -> dict:
    sender = int(sender_telegram_id)
    recipient = int(recipient_telegram_id)
    amount = int(amount)
    if sender == recipient:
        raise ValueError("You cannot gift credits to yourself.")
    if amount <= 0:
        raise ValueError("Gift amount must be greater than zero.")

    async with pool().acquire() as conn:
        async with conn.transaction():
            sender_account = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                sender,
            )
            if not sender_account:
                raise ValueError("Your Noyra account is not active.")
            target = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            await _reconcile_purchased_balance(conn, sender)
            wallet = await conn.fetchrow(
                "SELECT balance,purchased_balance,giftable_balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                sender,
            )
            balance = max(0, int(wallet["balance"])) if wallet else 0
            paid_balance = min(balance, max(0, int(wallet["purchased_balance"]))) if wallet else 0
            giftable = min(max(0, int(wallet["giftable_balance"])), paid_balance) if wallet else 0
            if giftable < amount:
                raise ValueError(
                    f"You can gift up to {giftable:,} credits. Launch/referral bonuses and daily free credits cannot be gifted."
                )
            if int(wallet["balance"]) < amount:
                raise ValueError("Your available credit balance is too low.")
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance-$2,
                       purchased_balance=GREATEST(0,purchased_balance-$2),
                       giftable_balance=GREATEST(0,giftable_balance-$2),updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'debit',$3,'Credit gift sent',$4::jsonb)""",
                sender, -amount, f"gift-send:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": recipient,
                            "purchased_credits_used": amount,
                            "giftable_credits_used": amount}),
            )
            await conn.execute(
                """INSERT INTO credit_gifts(id,sender_telegram_id,recipient_telegram_id,amount)
                   VALUES($1::uuid,$2,$3,$4)""",
                gift_id, sender, recipient, amount,
            )
    return {"gift_id": gift_id, "amount": amount, "sender_telegram_id": sender,
            "recipient_telegram_id": recipient}


async def claim_credit_gift(gift_id: str, recipient_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["recipient_telegram_id"]) != int(recipient_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            recipient = int(recipient_telegram_id)
            active = await conn.fetchrow(
                "SELECT telegram_id FROM user_accounts WHERE telegram_id=$1 AND role='user' AND account_status='active' FOR UPDATE",
                recipient,
            )
            if not active:
                return {"status": "inactive", "amount": int(gift["amount"]),
                        "sender_telegram_id": int(gift["sender_telegram_id"])}
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance,updated_at)
                   VALUES($1,$2,$2,$2,NOW())
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       purchased_balance=credit_accounts.purchased_balance+EXCLUDED.purchased_balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                recipient, int(gift["amount"]),
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Claimed credit gift',$4::jsonb)""",
                recipient, int(gift["amount"]), f"gift-claim:{gift_id}",
                json.dumps({"source": "user_gift", "sender_telegram_id": int(gift["sender_telegram_id"])}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='claimed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "claimed", "amount": int(gift["amount"]),
                    "sender_telegram_id": int(gift["sender_telegram_id"])}


async def reverse_credit_gift(gift_id: str, sender_telegram_id: int) -> dict | None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            gift = await conn.fetchrow(
                "SELECT * FROM credit_gifts WHERE id=$1::uuid FOR UPDATE",
                gift_id,
            )
            if not gift or int(gift["sender_telegram_id"]) != int(sender_telegram_id):
                return None
            if gift["status"] != "pending":
                return {"status": str(gift["status"]), "amount": int(gift["amount"]),
                        "recipient_telegram_id": int(gift["recipient_telegram_id"])}
            sender = int(sender_telegram_id)
            amount = int(gift["amount"])
            await conn.execute(
                """UPDATE credit_accounts
                   SET balance=balance+$2,
                       purchased_balance=COALESCE(purchased_balance,0)+$2,
                       giftable_balance=giftable_balance+$2,updated_at=NOW()
                   WHERE telegram_id=$1""",
                sender, amount,
            )
            await conn.execute(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Reversed pending credit gift',$4::jsonb)""",
                sender, amount, f"gift-reverse:{gift_id}",
                json.dumps({"source": "user_gift", "recipient_telegram_id": int(gift["recipient_telegram_id"]),
                            "purchased_credits_restored": amount}),
            )
            await conn.execute(
                "UPDATE credit_gifts SET status='reversed',resolved_at=NOW() WHERE id=$1::uuid",
                gift_id,
            )
            return {"status": "reversed", "amount": amount,
                    "recipient_telegram_id": int(gift["recipient_telegram_id"])}



async def create_support_ticket(
    telegram_id: int,
    *,
    display_name: str,
    username: str | None,
    issue: str,
) -> dict:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket_id = await conn.fetchval(
                """INSERT INTO support_tickets(telegram_id,display_name,username,issue)
                   VALUES($1,$2,$3,$4) RETURNING id""",
                int(telegram_id), str(display_name or "")[:200],
                str(username or "")[:100] or None, str(issue)[:2500],
            )
            row = await conn.fetchrow(
                """UPDATE support_tickets
                   SET ticket_code='NYR-' || LPAD(id::text,6,'0')
                   WHERE id=$1 RETURNING *""",
                int(ticket_id),
            )
    return dict(row)


async def get_support_ticket(ticket_code: str) -> dict | None:
    row = await pool().fetchrow(
        "SELECT * FROM support_tickets WHERE ticket_code=$1",
        str(ticket_code or "").strip().upper(),
    )
    return dict(row) if row else None


async def list_active_support_tickets(*, limit: int = 5, offset: int = 0) -> tuple[list[dict], int]:
    """Return a page of open/replied tickets and the total active count."""
    async with pool().acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','replied')"
        )
        rows = await conn.fetch(
            """SELECT * FROM support_tickets
               WHERE status IN ('open','replied')
               ORDER BY updated_at DESC, id DESC
               LIMIT $1 OFFSET $2""",
            max(1, min(int(limit), 20)), max(0, int(offset)),
        )
    return [dict(row) for row in rows], int(total or 0)


async def close_support_ticket(ticket_code: str, *, close_reason: str | None = None) -> bool:
    result = await pool().execute(
        """UPDATE support_tickets
           SET status='closed', close_reason=$2, updated_at=NOW()
           WHERE ticket_code=$1 AND status IN ('open','replied')""",
        str(ticket_code or "").strip().upper(),
        str(close_reason)[:1500] if close_reason else None,
    )
    return result.endswith(" 1")


async def add_support_ticket_reply(ticket_code: str, admin_telegram_id: int, reply_text: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            ticket = await conn.fetchrow(
                "SELECT id,status FROM support_tickets WHERE ticket_code=$1 FOR UPDATE",
                str(ticket_code or "").strip().upper(),
            )
            if not ticket:
                raise ValueError("Support ticket not found.")
            if ticket["status"] == "closed":
                raise ValueError("Support ticket is closed.")
            await conn.execute(
                """INSERT INTO support_ticket_replies(ticket_id,admin_telegram_id,reply_text)
                   VALUES($1,$2,$3)""",
                int(ticket["id"]), int(admin_telegram_id), str(reply_text)[:3500],
            )
            await conn.execute(
                """UPDATE support_tickets
                   SET status='replied',last_replied_at=NOW(),updated_at=NOW()
                   WHERE id=$1""",
                int(ticket["id"]),
            )


async def get_bot_setting(key: str, default: str = "") -> str:
    row = await pool().fetchrow(
        "SELECT value FROM bot_settings WHERE key=$1",
        str(key),
    )
    return str(row["value"]) if row else str(default)


async def is_maintenance_mode() -> bool:
    return (await get_bot_setting("maintenance_mode", "false")).lower() == "true"


async def set_maintenance_mode(enabled: bool) -> bool:
    """Persist maintenance mode and return True only when the state changes."""
    value = "true" if enabled else "false"
    event_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('maintenance_mode',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                WHERE bot_settings.value <> EXCLUDED.value
                RETURNING value
                """,
                value,
            )
            if changed is None:
                return False
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES($1,NOW()::text,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                event_key,
            )
            return True


async def pause_generation(reason: str) -> bool:
    """Atomically pause provider calls and return True only for the first worker."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            changed = await conn.fetchval(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_paused','true',NOW())
                ON CONFLICT(key) DO UPDATE
                SET value='true',updated_at=NOW()
                WHERE bot_settings.value <> 'true'
                RETURNING value
                """
            )
            await conn.execute(
                """
                INSERT INTO bot_settings(key,value,updated_at)
                VALUES('provider_generation_pause_reason',$1,NOW())
                ON CONFLICT(key) DO UPDATE
                SET value=EXCLUDED.value,updated_at=NOW()
                """,
                str(reason)[:4000],
            )
            return changed is not None


async def resume_generation() -> None:
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_paused','false',NOW())
        ON CONFLICT(key) DO UPDATE SET value='false',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_pause_reason','',NOW())
        ON CONFLICT(key) DO UPDATE SET value='',updated_at=NOW()
        """
    )
    await pool().execute(
        """
        INSERT INTO bot_settings(key,value,updated_at)
        VALUES('provider_generation_resumed_at',NOW()::text,NOW())
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()
        """
    )


def _model_cost_usd(
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    cache_hit_input_tokens: int | None = None,
    at: datetime | None = None,
) -> Decimal | None:
    if input_tokens is None or output_tokens is None:
        return None
    try:
        model_key = str(model or "").strip().lower()
        pricing = json.loads(get_settings().MODEL_PRICING_JSON or "{}")
        rates = next(
            (value for key, value in pricing.items() if str(key).strip().lower() == model_key),
            None,
        )
        if isinstance(rates, dict):
            input_rate = Decimal(str(rates["input_per_million_usd"]))
            output_rate = Decimal(str(rates["output_per_million_usd"]))
            cache_hit_rate = Decimal(str(rates.get("cache_hit_input_per_million_usd", input_rate)))
        elif model_key in {
            "deepseek-v4-flash", "deepseek-v4-flash-vision-exp", "deepseek-flash",
            "deepseek/deepseek-v4-flash", "deepseek/deepseek-flash",
        }:
            input_rate, output_rate = _deepseek_flash_rates(at)
            cache_hit_rate = input_rate * Decimal("0.02")
        else:
            return None
        hit_tokens = max(0, min(int(input_tokens), int(cache_hit_input_tokens or 0)))
        miss_tokens = max(0, int(input_tokens) - hit_tokens)
        if min(input_rate, output_rate, cache_hit_rate) < 0:
            return None
        return (
            Decimal(miss_tokens) * input_rate
            + Decimal(hit_tokens) * cache_hit_rate
            + Decimal(int(output_tokens or 0)) * output_rate
        ) / Decimal(1_000_000)
    except (ValueError, TypeError, KeyError, InvalidOperation, json.JSONDecodeError):
        return None


async def save_provider_usage(
    *, request_id: str, telegram_id: int, provider: str, model: str,
    request_type: str, mode: str, input_tokens: int | None,
    output_tokens: int | None, total_tokens: int | None,
    cache_hit_input_tokens: int | None = None,
    cache_miss_input_tokens: int | None = None,
) -> None:
    if request_type not in {"generation", "judge"}:
        raise ValueError("Invalid provider request type.")
    hit_tokens = max(0, int(cache_hit_input_tokens or 0)) if cache_hit_input_tokens is not None else None
    miss_tokens = max(0, int(cache_miss_input_tokens or 0)) if cache_miss_input_tokens is not None else None
    cost = _model_cost_usd(
        model, input_tokens, output_tokens,
        cache_hit_input_tokens=hit_tokens,
    )
    await pool().execute(
        """INSERT INTO provider_usage_events(
            request_id,telegram_id,provider,model,request_type,mode,
            input_tokens,output_tokens,total_tokens,estimated_cost_usd,
            cache_hit_input_tokens,cache_miss_input_tokens
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
        str(request_id), int(telegram_id), str(provider), str(model), request_type,
        str(mode or "basic"), input_tokens, output_tokens, total_tokens, cost,
        hit_tokens, miss_tokens,
    )


async def get_provider_usage_summary(days: int = 30) -> list[dict]:
    clean_days = max(1, min(int(days), 365))
    # Backfill only cache-aware rows where the provider supplied cache counters.
    # Historical rows without those counters retain the conservative cache-miss estimate.
    await pool().execute(
        """UPDATE provider_usage_events
           SET estimated_cost_usd = (
               (GREATEST(input_tokens - COALESCE(cache_hit_input_tokens,0),0)
                    * CASE
                        WHEN EXTRACT(ISODOW FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 5
                         AND (EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 3
                           OR EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 6 AND 9)
                        THEN 0.30 ELSE 0.15 END)
               + (LEAST(input_tokens,COALESCE(cache_hit_input_tokens,0))
                    * CASE
                        WHEN EXTRACT(ISODOW FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 5
                         AND (EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 3
                           OR EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 6 AND 9)
                        THEN 0.006 ELSE 0.003 END)
               + (output_tokens * CASE
                    WHEN EXTRACT(ISODOW FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 5
                     AND (EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 1 AND 3
                       OR EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC') BETWEEN 6 AND 9)
                    THEN 1.20 ELSE 0.60 END)
           ) / 1000000.0
           WHERE LOWER(model) IN (
             'deepseek-v4-flash','deepseek-v4-flash-vision-exp','deepseek-flash',
             'deepseek/deepseek-v4-flash','deepseek/deepseek-flash'
           )
             AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL
             AND created_at >= NOW() - ($1::int * INTERVAL '1 day')
             AND (estimated_cost_usd IS NULL OR cache_hit_input_tokens IS NOT NULL)""",
        clean_days,
    )
    rows = await pool().fetch(
        """SELECT (pue.created_at AT TIME ZONE 'UTC')::date AS usage_date,
                  pue.telegram_id,tp.username,tp.display_name, pue.provider,pue.model,pue.mode,pue.request_type,
                  COUNT(*) AS calls,
                  COALESCE(SUM(pue.input_tokens),0) AS input_tokens,
                  COALESCE(SUM(pue.output_tokens),0) AS output_tokens,
                  COALESCE(SUM(pue.total_tokens),0) AS total_tokens,
                  COALESCE(SUM(pue.cache_hit_input_tokens),0) AS cache_hit_input_tokens,
                  COALESCE(SUM(pue.cache_miss_input_tokens),0) AS cache_miss_input_tokens,
                  COUNT(*) FILTER (
                      WHERE pue.cache_hit_input_tokens IS NOT NULL
                         OR pue.cache_miss_input_tokens IS NOT NULL
                  ) AS cache_counter_calls,
                  MAX(pue.created_at) AS latest_at,
                  SUM(pue.estimated_cost_usd) AS estimated_cost_usd
           FROM provider_usage_events pue
           LEFT JOIN telegram_profiles tp ON tp.telegram_id=pue.telegram_id
           WHERE pue.created_at >= NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY usage_date,pue.telegram_id,tp.username,tp.display_name,pue.provider,pue.model,pue.mode,pue.request_type
           ORDER BY latest_at DESC,usage_date DESC,pue.provider,pue.model,pue.mode,pue.request_type,pue.telegram_id""",
        clean_days,
    )
    return [dict(row) for row in rows]


REPLY_MODES = {"basic", "custom", "plus", "ultra"}


async def get_creator_reply_mode(telegram_id: int, role: str | None = None) -> str:
    if role is None:
        role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    row = await pool().fetchrow(
        "SELECT reply_mode,reply_mode_selected FROM creator_profiles WHERE telegram_id=$1",
        int(telegram_id),
    )
    clean_role = str(role or "").lower()
    if row and str(row["reply_mode"] or "").lower() in REPLY_MODES:
        if bool(row["reply_mode_selected"]) or clean_role not in {"admin", "super_admin"}:
            return str(row["reply_mode"]).lower()
    return "plus" if clean_role in {"admin", "super_admin"} else "basic"


async def set_creator_reply_mode(telegram_id: int, mode: str) -> None:
    clean = str(mode or "").strip().lower()
    if clean not in REPLY_MODES:
        raise ValueError("Choose Basic, Custom, Plus or Ultra.")
    await pool().execute(
        """INSERT INTO creator_profiles(telegram_id,style_json,reply_mode,reply_mode_selected,updated_at)
           VALUES($1,'{}'::jsonb,$2,TRUE,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET reply_mode=EXCLUDED.reply_mode,reply_mode_selected=TRUE,updated_at=NOW()""",
        int(telegram_id), clean,
    )


async def get_reply_credit_cost(telegram_id: int, role: str) -> int:
    clean_role = str(role or "").strip().lower()
    if clean_role == "super_admin":
        return 0
    mode = await get_creator_reply_mode(telegram_id, clean_role)
    if clean_role == "admin":
        return {"basic": 1, "custom": 1, "plus": 1, "ultra": 2}[mode]
    return {"basic": 1, "custom": 2, "plus": 2, "ultra": 3}[mode]


async def add_purchase_credits(
    telegram_id: int,
    amount: int,
    *,
    reference: str,
    admin_telegram_id: int,
) -> dict:
    """Credit a Super Admin-issued P•C purchase and its locked referral commission atomically."""
    target_id = int(telegram_id)
    amount = int(amount)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Purchase credits must be between 1 and 1,000,000,000.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            target = await conn.fetchrow(
                """SELECT ua.telegram_id,uo.referred_by,tp.display_name,tp.username
                   FROM user_accounts ua
                   LEFT JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1 AND ua.role='user' AND ua.account_status='active'
                   FOR UPDATE OF ua""",
                target_id,
            )
            if not target:
                raise ValueError("The recipient is not an active Noyra user.")
            credited = await conn.fetchrow(
                """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                   VALUES($1,$2,'credit',$3,'Purchased credits issued by Super Admin',$4::jsonb)
                   ON CONFLICT(reference) DO NOTHING RETURNING id""",
                target_id, amount, str(reference),
                json.dumps({"source":"admin_purchase","admin_telegram_id":int(admin_telegram_id)}),
            )
            if not credited:
                raise ValueError("This P•C transaction was already processed.")
            await conn.execute(
                """INSERT INTO credit_accounts(telegram_id,balance,purchased_balance,giftable_balance)
                   VALUES($1,$2,$2,$2)
                   ON CONFLICT(telegram_id) DO UPDATE
                   SET balance=credit_accounts.balance+EXCLUDED.balance,
                       purchased_balance=credit_accounts.purchased_balance+EXCLUDED.purchased_balance,
                       giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                       updated_at=NOW()""",
                target_id, amount,
            )
            commission_info = None
            referrer_id = int(target["referred_by"]) if target["referred_by"] else None
            if referrer_id:
                await conn.execute(
                    """INSERT INTO referral_commission_state(
                           referrer_telegram_id,referred_telegram_id,commission_percent
                       )
                       SELECT $1,$2,
                         CASE WHEN ua.role='super_admin' THEN 0
                              WHEN ua.role='admin' OR EXISTS(
                                SELECT 1 FROM reply_admins ra
                                WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                              ) THEN 25 ELSE 5 END
                       FROM user_accounts ua WHERE ua.telegram_id=$1
                       ON CONFLICT(referred_telegram_id) DO NOTHING""",
                    referrer_id, target_id,
                )
                state = await conn.fetchrow(
                    """SELECT purchased_credits,credited_commission,commission_percent
                       FROM referral_commission_state
                       WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                       FOR UPDATE""",
                    referrer_id, target_id,
                )
                if state:
                    percent = int(state["commission_percent"])
                    purchased_total = int(state["purchased_credits"]) + amount
                    commission_total = purchased_total * percent // 100
                    commission = max(0, commission_total - int(state["credited_commission"]))
                    await conn.execute(
                        """UPDATE referral_commission_state
                           SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                           WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2""",
                        referrer_id, target_id, purchased_total,
                        int(state["credited_commission"]) + commission,
                    )
                    if commission > 0:
                        commission_ref = f"referral-purchase:{reference}"
                        commission_row = await conn.fetchrow(
                            """INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id""",
                            referrer_id, commission, commission_ref,
                            f"{percent}% referral commission from {amount} purchased credits",
                            json.dumps({"referred_user_id":target_id,"purchase_credits":amount,
                                        "commission_percent":percent,"purchase_reference":reference}),
                        )
                        if commission_row:
                            await conn.execute(
                                """INSERT INTO credit_accounts(telegram_id,balance)
                                   VALUES($1,$2)
                                   ON CONFLICT(telegram_id) DO UPDATE
                                   SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                                referrer_id, commission,
                            )
                            commission_info = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": percent,
                            }
            return {
                "telegram_id": target_id,
                "amount": amount,
                "display_name": str(target["display_name"] or ""),
                "username": str(target["username"] or ""),
                "referral_commission": commission_info,
            }


async def has_unlimited_generation_access(telegram_id: int) -> bool:
    """Subscriptions grant a 400-credit daily allowance, not unlimited generation."""
    return False

# Multi-account Telegram Raid Reader. Ciphertext is supplied by raid_reader.py;
# this repository layer never decrypts or logs account credentials.
async def create_raid_reader_account(
    *, label: str, phone: str, encrypted_api_id: str,
    encrypted_api_hash: str, encrypted_session: str,
    reader_telegram_id: int, owner_telegram_id: int,
) -> int:
    return int(await pool().fetchval(
        """INSERT INTO raid_reader_accounts(
               label,phone,encrypted_api_id,encrypted_api_hash,encrypted_session,
               reader_telegram_id,owner_telegram_id,enabled,status,last_error,updated_at
           ) VALUES($1,$2,$3,$4,$5,$6,$7,TRUE,'disconnected',NULL,NOW())
           RETURNING id""",
        str(label)[:48], str(phone)[:40], str(encrypted_api_id),
        str(encrypted_api_hash), str(encrypted_session),
        int(reader_telegram_id), int(owner_telegram_id),
    ))


async def set_raid_reader_account_identity(
    account_id: int, reader_telegram_id: int, owner_telegram_id: int | None = None,
) -> None:
    await pool().execute(
        """UPDATE raid_reader_accounts
           SET reader_telegram_id=$2,
               owner_telegram_id=COALESCE(owner_telegram_id,$3),
               updated_at=NOW()
           WHERE id=$1""",
        int(account_id), int(reader_telegram_id),
        int(owner_telegram_id) if owner_telegram_id is not None else None,
    )


async def set_raid_reader_account_owner(account_id: int, owner_telegram_id: int) -> bool:
    result = await pool().execute(
        """UPDATE raid_reader_accounts SET owner_telegram_id=$2,updated_at=NOW() WHERE id=$1""",
        int(account_id), int(owner_telegram_id),
    )
    return result.endswith("1")


async def get_raid_reader_owner(reader_telegram_id: int) -> int | None:
    value = await pool().fetchval(
        """SELECT owner_telegram_id
           FROM raid_reader_accounts
           WHERE reader_telegram_id=$1 AND enabled=TRUE
             AND owner_telegram_id IS NOT NULL
           ORDER BY id DESC LIMIT 1""",
        int(reader_telegram_id),
    )
    return int(value) if value is not None else None


async def list_raid_reader_accounts(*, include_secrets: bool = False) -> list[dict]:
    columns = (
        "id,label,phone,encrypted_api_id,encrypted_api_hash,encrypted_session,reader_telegram_id,owner_telegram_id,enabled,status,last_error,last_seen_at,created_at,updated_at"
        if include_secrets else
        "id,label,phone,reader_telegram_id,owner_telegram_id,enabled,status,last_error,last_seen_at,created_at,updated_at"
    )
    rows = await pool().fetch(f"SELECT {columns} FROM raid_reader_accounts ORDER BY id")
    return [dict(row) for row in rows]


async def get_raid_reader_account(account_id: int) -> dict | None:
    row = await pool().fetchrow(
        """SELECT id,label,phone,encrypted_api_id,encrypted_api_hash,encrypted_session,
                  reader_telegram_id,owner_telegram_id,enabled,status,last_error,last_seen_at,created_at,updated_at
           FROM raid_reader_accounts WHERE id=$1""",
        int(account_id),
    )
    return dict(row) if row else None


async def set_raid_reader_account_enabled(account_id: int, enabled: bool) -> bool:
    result = await pool().execute(
        """UPDATE raid_reader_accounts
           SET enabled=$2,status=CASE WHEN $2 THEN 'disconnected' ELSE 'disconnected' END,
               last_error=NULL,updated_at=NOW()
           WHERE id=$1""",
        int(account_id), bool(enabled),
    )
    return result.endswith("1")


async def set_raid_reader_account_status(
    account_id: int, status: str, error: str | None = None,
) -> None:
    allowed = {"disconnected", "connecting", "connected", "error", "unauthorized"}
    safe_status = status if status in allowed else "error"
    await pool().execute(
        """UPDATE raid_reader_accounts
           SET status=$2,last_error=$3,
               last_seen_at=CASE WHEN $2='connected' THEN NOW() ELSE last_seen_at END,
               updated_at=NOW()
           WHERE id=$1""",
        int(account_id), safe_status, (str(error)[:500] if error else None),
    )


async def delete_raid_reader_account(account_id: int) -> bool:
    result = await pool().execute(
        "DELETE FROM raid_reader_accounts WHERE id=$1",
        int(account_id),
    )
    return result.endswith("1")


async def rename_raid_reader_account(account_id: int, label: str) -> bool:
    result = await pool().execute(
        "UPDATE raid_reader_accounts SET label=$2,updated_at=NOW() WHERE id=$1",
        int(account_id), str(label)[:48],
    )
    return result.endswith("1")


# One-time invite links for user-owned Raid Reader sessions.
async def create_raid_reader_invite(*, token: str, invited_telegram_id: int, invited_by: int, expires_in_hours: int = 24) -> None:
    await pool().execute(
        """INSERT INTO raid_reader_invites(token, invited_telegram_id, invited_by, expires_at)
           VALUES($1,$2,$3,NOW() + ($4 * INTERVAL '1 hour'))""",
        str(token), int(invited_telegram_id), int(invited_by), int(expires_in_hours),
    )


async def consume_raid_reader_invite(token: str, telegram_id: int) -> bool:
    result = await pool().execute(
        """UPDATE raid_reader_invites SET used_at=NOW()
           WHERE token=$1 AND invited_telegram_id=$2 AND used_at IS NULL
             AND expires_at > NOW()""",
        str(token), int(telegram_id),
    )
    return result.endswith("1")
