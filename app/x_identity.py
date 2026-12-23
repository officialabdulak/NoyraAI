from __future__ import annotations

import asyncio
import html
import logging
import json
import math
import re
from datetime import datetime, timedelta, timezone

import httpx

from .config import get_settings
from .db import pool

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS x_linked_accounts (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    x_user_id TEXT NOT NULL,
    x_username TEXT NOT NULL,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    initial_check_pending BOOLEAN NOT NULL DEFAULT FALSE,
    verification_status TEXT NOT NULL DEFAULT 'linked',
    last_successful_verification_at TIMESTAMPTZ,
    verification_baseline_at TIMESTAMPTZ,
    next_check_at TIMESTAMPTZ,
    last_attempt_at TIMESTAMPTZ,
    review_required BOOLEAN NOT NULL DEFAULT FALSE,
    last_result JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_x_linked_accounts_x_user_id
ON x_linked_accounts(x_user_id);
CREATE INDEX IF NOT EXISTS ix_x_linked_accounts_due
ON x_linked_accounts(next_check_at)
WHERE next_check_at IS NOT NULL;

CREATE OR REPLACE FUNCTION invalidate_access_verification_for_x_link()
RETURNS trigger
LANGUAGE plpgsql
AS $x_access_verify$
BEGIN
    IF TG_OP = 'DELETE' THEN
        UPDATE user_accounts SET access_verified=FALSE
        WHERE telegram_id=OLD.telegram_id;
        RETURN OLD;
    END IF;
    UPDATE user_accounts SET access_verified=FALSE
    WHERE telegram_id=NEW.telegram_id;
    RETURN NEW;
END;
$x_access_verify$;

DROP TRIGGER IF EXISTS trg_x_link_access_verification_insert_delete ON x_linked_accounts;
CREATE TRIGGER trg_x_link_access_verification_insert_delete
AFTER INSERT OR DELETE ON x_linked_accounts
FOR EACH ROW EXECUTE FUNCTION invalidate_access_verification_for_x_link();

DROP TRIGGER IF EXISTS trg_x_link_access_verification_change ON x_linked_accounts;
CREATE TRIGGER trg_x_link_access_verification_change
AFTER UPDATE OF x_user_id ON x_linked_accounts
FOR EACH ROW EXECUTE FUNCTION invalidate_access_verification_for_x_link();

CREATE TABLE IF NOT EXISTS x_link_pending (
    telegram_id BIGINT PRIMARY KEY REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
    x_username TEXT NOT NULL DEFAULT '',
    awaiting_username BOOLEAN NOT NULL DEFAULT FALSE,
    prompt_chat_id BIGINT,
    prompt_message_id BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE x_link_pending ADD COLUMN IF NOT EXISTS awaiting_username BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE x_link_pending ADD COLUMN IF NOT EXISTS prompt_chat_id BIGINT;
ALTER TABLE x_link_pending ADD COLUMN IF NOT EXISTS prompt_message_id BIGINT;
"""

def normalize_username(value: str) -> str:
    value = str(value or "").strip()
    if value.startswith("https://x.com/") or value.startswith("https://twitter.com/"):
        value = value.split("/", 3)[-1].split("?", 1)[0]
    value = value.strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", value):
        raise ValueError("Send a valid X username, without spaces.")
    return value

async def ensure_schema() -> None:
    await pool().execute(SCHEMA)

async def save_setup_prompt(
    telegram_id: int, chat_id: int, prompt_message_id: int
) -> None:
    await pool().execute(
        """INSERT INTO x_link_pending(
             telegram_id,x_username,awaiting_username,prompt_chat_id,prompt_message_id
           ) VALUES($1,'',TRUE,$2,$3)
           ON CONFLICT(telegram_id) DO UPDATE
           SET x_username='',awaiting_username=TRUE,
               prompt_chat_id=EXCLUDED.prompt_chat_id,
               prompt_message_id=EXCLUDED.prompt_message_id,
               updated_at=NOW()""",
        int(telegram_id), int(chat_id), int(prompt_message_id),
    )


async def begin_username_input(
    telegram_id: int, chat_id: int, prompt_message_id: int
) -> None:
    await pool().execute(
        """INSERT INTO x_link_pending(
             telegram_id,x_username,awaiting_username,prompt_chat_id,prompt_message_id
           ) VALUES($1,'',TRUE,$2,$3)
           ON CONFLICT(telegram_id) DO UPDATE
           SET x_username='',awaiting_username=TRUE,
               prompt_chat_id=EXCLUDED.prompt_chat_id,
               prompt_message_id=EXCLUDED.prompt_message_id,
               updated_at=NOW()""",
        int(telegram_id), int(chat_id), int(prompt_message_id),
    )


async def get_pending_input_state(telegram_id: int) -> dict | None:
    row = await pool().fetchrow(
        """SELECT x_username,awaiting_username,prompt_chat_id,prompt_message_id
           FROM x_link_pending WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return dict(row) if row else None


async def set_pending_username(telegram_id: int, username: str) -> None:
    clean = normalize_username(username)
    await pool().execute(
        """UPDATE x_link_pending
           SET x_username=$2,awaiting_username=FALSE,updated_at=NOW()
           WHERE telegram_id=$1 AND awaiting_username=TRUE""",
        int(telegram_id), clean,
    )

async def get_pending_username(telegram_id: int) -> str | None:
    return await pool().fetchval(
        "SELECT x_username FROM x_link_pending WHERE telegram_id=$1",
        int(telegram_id),
    )

async def claim_pending_username(telegram_id: int) -> str | None:
    return await pool().fetchval(
        "DELETE FROM x_link_pending WHERE telegram_id=$1 RETURNING x_username",
        int(telegram_id),
    )


async def clear_pending_username(telegram_id: int) -> None:
    await pool().execute("DELETE FROM x_link_pending WHERE telegram_id=$1", int(telegram_id))

async def get_linked_account(telegram_id: int) -> dict | None:
    row = await pool().fetchrow(
        """SELECT telegram_id,x_user_id,x_username,linked_at,verification_status
           FROM x_linked_accounts WHERE telegram_id=$1""",
        int(telegram_id),
    )
    return dict(row) if row else None

async def fetch_x_profile(username: str) -> dict:
    clean = normalize_username(username)
    social_key = str(get_settings().SOCIALDATA_API_KEY or "").strip()
    twitter_key = str(get_settings().TWITTERAPIS_API_KEY or "").strip()
    timeout = httpx.Timeout(20, connect=8)
    profile = None

    async with httpx.AsyncClient(timeout=timeout) as client:
        if social_key:
            try:
                response = await client.get(
                    f"https://api.socialdata.tools/twitter/user/{clean}",
                    headers={"Authorization": f"Bearer {social_key}", "Accept": "application/json"},
                )
                response.raise_for_status()
                profile = response.json()
                if not isinstance(profile, dict) or not (profile.get("id_str") or profile.get("id")):
                    profile = None
            except httpx.HTTPError:
                logger.warning("[X_IDENTITY] SocialData profile lookup failed; trying TwitterAPIs fallback.")
                profile = None
        if not profile and twitter_key:
            response = await client.get(
                "https://api.twitterapis.com/twitter/user/info",
                headers={"Authorization": f"Bearer {twitter_key}", "Accept": "application/json"},
                params={"username": clean},
            )
            response.raise_for_status()
            payload = response.json()
            profile = payload.get("user") or payload.get("data") or payload

    if not isinstance(profile, dict) or profile.get("unavailable"):
        raise ValueError("I couldn't find that X account. Check the username and try again.")
    x_user_id = str(profile.get("id_str") or profile.get("id") or profile.get("user_id") or "").strip()
    canonical = str(profile.get("screen_name") or profile.get("username") or profile.get("userName") or clean).strip().lstrip("@")
    if not x_user_id or not canonical:
        raise ValueError("I couldn't read that X profile. Please try again.")
    return {"x_user_id": x_user_id, "x_username": canonical, "name": str(profile.get("name") or "")}

async def has_active_subscription(telegram_id: int) -> bool:
    return bool(await pool().fetchval(
        """SELECT EXISTS(
             SELECT 1 FROM user_subscriptions
             WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
           )""",
        int(telegram_id),
    ))

async def save_link(telegram_id: int, profile: dict, *, subscriber: bool) -> list[int]:
    await pool().execute(
        """INSERT INTO x_linked_accounts(
             telegram_id,x_user_id,x_username,initial_check_pending,
             verification_status,verification_baseline_at
           )
           VALUES($1,$2,$3,$4,$5,NOW())
           ON CONFLICT(telegram_id) DO UPDATE SET
             x_user_id=EXCLUDED.x_user_id,
             x_username=EXCLUDED.x_username,
             updated_at=NOW(),
             initial_check_pending=EXCLUDED.initial_check_pending,
             verification_status=EXCLUDED.verification_status,
             verification_baseline_at=NOW(),
             last_successful_verification_at=NULL,
             next_check_at=NULL,
             last_attempt_at=NULL,
             review_required=FALSE,
             last_result='{}'::jsonb""",
        int(telegram_id), str(profile["x_user_id"]), str(profile["x_username"]),
        bool(subscriber), "initial_pending" if subscriber else "linked",
    )
    await clear_pending_username(telegram_id)
    rows = await pool().fetch(
        """SELECT telegram_id FROM x_linked_accounts
           WHERE x_user_id=$1 AND telegram_id<>$2 ORDER BY linked_at""",
        str(profile["x_user_id"]), int(telegram_id),
    )
    return [int(row["telegram_id"]) for row in rows]

def _profile_author_id(reply: dict) -> str:
    author = reply.get("author") or reply.get("user") or reply.get("user_info") or {}
    value = (
        reply.get("authorId") or reply.get("author_id") or reply.get("userId")
        or reply.get("user_id")
        or (author.get("id") if isinstance(author, dict) else None)
        or (author.get("id_str") if isinstance(author, dict) else None)
        or (author.get("userId") if isinstance(author, dict) else None)
        or ""
    )
    return str(value).strip()

async def _tweet_has_reply_from_user(
    tweet_id: str,
    conversation_id: str,
    x_user_id: str,
    x_username: str,
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
) -> bool:
    cursor = ""
    seen_tweet_ids: set[str] = set()
    for _ in range(100):
        params = {"query": f"conversation_id:{conversation_id} from:{x_username}", "compact": "1"}
        if cursor:
            params["cursor"] = cursor
        response = await client.get(
            f"{base_url}/tweet/advanced_search",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            params=params,
        )
        response.raise_for_status()
        payload = response.json()
        tweets = payload.get("tweets") or []
        if not tweets:
            return False
        for tweet in tweets:
            if not isinstance(tweet, dict):
                continue
            result_id = str(tweet.get("id") or tweet.get("id_str") or "")
            if result_id in seen_tweet_ids:
                continue
            seen_tweet_ids.add(result_id)
            if _profile_author_id(tweet) != str(x_user_id):
                continue
            reply_to_id = str(tweet.get("in_reply_to_status_id_str") or tweet.get("in_reply_to_status_id") or tweet.get("inReplyToId") or "")
            result_conversation_id = str(tweet.get("conversation_id") or tweet.get("conversationId") or "")
            is_reply = bool(tweet.get("is_reply") or tweet.get("isReply") or reply_to_id)
            belongs_to_conversation = result_conversation_id == str(tweet_id) or reply_to_id == str(tweet_id)
            if is_reply and belongs_to_conversation and result_id != str(tweet_id):
                return True
        next_cursor = str(payload.get("next_cursor") or "")
        if not next_cursor or next_cursor == cursor:
            return False
        cursor = next_cursor
    raise RuntimeError("X reply search reached the 100-page safety cap; verification is inconclusive")

async def fetch_current_x_username(x_user_id: str) -> str:
    social_key = str(get_settings().SOCIALDATA_API_KEY or "").strip()
    twitter_key = str(get_settings().TWITTERAPIS_API_KEY or "").strip()
    timeout = httpx.Timeout(20, connect=8)
    profile = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        if social_key:
            try:
                response = await client.get(
                    f"https://api.socialdata.tools/twitter/user/{x_user_id}",
                    headers={"Authorization": f"Bearer {social_key}", "Accept": "application/json"},
                )
                response.raise_for_status()
                profile = response.json()
                if not isinstance(profile, dict) or not (profile.get("id_str") or profile.get("id")):
                    profile = None
            except httpx.HTTPError:
                logger.warning("[X_IDENTITY] SocialData ID lookup failed; trying TwitterAPIs fallback.")
                profile = None
        if not profile and twitter_key:
            response = await client.get(
                "https://api.twitterapis.com/twitter/user/info_by_id",
                headers={"Authorization": f"Bearer {twitter_key}", "Accept": "application/json"},
                params={"user_id": str(x_user_id)},
            )
            response.raise_for_status()
            payload = response.json()
            profile = payload.get("user") or payload.get("data") or payload
    if not isinstance(profile, dict):
        raise RuntimeError("Linked X account could not be resolved by its stable user ID")
    username = str(profile.get("screen_name") or profile.get("username") or profile.get("userName") or "").strip().lstrip("@")
    if not username:
        raise RuntimeError("Linked X account could not be resolved by its stable user ID")
    return username

async def _sample_tweet_ids(telegram_id: int, *, initial: bool, baseline: datetime | None) -> list[str]:
    if initial:
        rows = await pool().fetch(
            """SELECT tweet_id FROM (
                 SELECT DISTINCT tweet_id FROM delivered_replies
                 WHERE telegram_id=$1
               ) history
               ORDER BY random() LIMIT 100""",
            int(telegram_id),
        )
    else:
        rows = await pool().fetch(
            """SELECT tweet_id FROM (
                 SELECT DISTINCT dr.tweet_id
                 FROM delivered_replies dr
                 JOIN credit_ledger cl ON cl.reference='reply:'||dr.request_id
                 WHERE dr.telegram_id=$1
                   AND dr.created_at>COALESCE($2::timestamptz,'epoch'::timestamptz)
                   AND COALESCE((cl.metadata->>'subscription_credits_used')::int,0)>0
               ) recent
               ORDER BY random() LIMIT 100""",
            int(telegram_id), baseline,
        )
    return [str(row["tweet_id"]) for row in rows]

async def _fetch_available_tweet_conversations(
    tweet_ids: list[str],
    client: httpx.AsyncClient | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, str]:
    from .twitter import fetch_tweets

    fetched = await fetch_tweets(tweet_ids)
    return {
        tweet_id: str(tweet.get("conversation_id") or tweet_id)
        for tweet_id, tweet in fetched.items()
    }

async def _verify_sample(tweet_ids: list[str], x_user_id: str, x_username: str) -> dict:
    api_key = str(get_settings().TWITTERAPIS_API_KEY or "").strip()
    if not api_key:
        raise RuntimeError("TwitterAPIs.com API key is not configured in encrypted settings.")
    base_url = "https://api.twitterapis.com/twitter"
    semaphore = asyncio.Semaphore(5)
    timeout = httpx.Timeout(25, connect=8)
    async with httpx.AsyncClient(timeout=timeout) as client:
        available = await _fetch_available_tweet_conversations(tweet_ids)
        eligible_ids = list(available)
        if len(eligible_ids) < 10:
            return {
                "sample_size": len(eligible_ids),
                "matches": 0,
                "required": math.ceil(len(eligible_ids) * 0.90),
                "passed": False,
                "inconclusive": True,
                "reason": "fewer_than_10_accessible_tweet_links",
            }

        async def check(tweet_id: str):
            async with semaphore:
                return await _tweet_has_reply_from_user(
                    tweet_id, available[tweet_id], x_user_id, x_username,
                    client, base_url, api_key,
                )

        results = await asyncio.gather(
            *(check(tweet_id) for tweet_id in eligible_ids),
            return_exceptions=True,
        )
    errors = [item for item in results if isinstance(item, BaseException)]
    if errors:
        raise RuntimeError(f"{len(errors)} of {len(eligible_ids)} X reply searches failed; verification is inconclusive")
    matches = sum(1 for item in results if item is True)
    required = math.ceil(len(eligible_ids) * 0.90)
    return {
        "sample_size": len(eligible_ids),
        "unavailable_links": len(tweet_ids) - len(eligible_ids),
        "matches": matches,
        "required": required,
        "passed": matches >= required,
    }

def _next_daily_check() -> datetime:
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).date()
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, 1, 0, tzinfo=timezone.utc)

async def _send_admin_alert(bot, text: str) -> None:
    for admin_id in sorted(get_settings().super_admin_ids):
        try:
            await bot.send_message(int(admin_id), text, parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            logger.exception("[X_IDENTITY] Could not notify Super Admin %s", admin_id)

async def _run_verification(bot, row: dict, *, initial: bool) -> None:
    telegram_id = int(row["telegram_id"])
    x_user_id = str(row["x_user_id"])
    username = html.escape(str(row["x_username"]))
    baseline = row.get("verification_baseline_at")
    await pool().execute(
        """UPDATE x_linked_accounts SET last_attempt_at=NOW(),next_check_at=NULL
           WHERE telegram_id=$1""",
        telegram_id,
    )
    try:
        if initial:
            recent_activity = await pool().fetchval(
                """SELECT EXISTS(SELECT 1 FROM delivered_replies
                   WHERE telegram_id=$1 AND created_at>=NOW()-INTERVAL '3 days')""",
                telegram_id,
            )
        else:
            recent_activity = await pool().fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM delivered_replies dr
                     JOIN credit_ledger cl ON cl.reference='reply:'||dr.request_id
                     WHERE dr.telegram_id=$1
                       AND dr.created_at>=NOW()-INTERVAL '3 days'
                       AND COALESCE((cl.metadata->>'subscription_credits_used')::int,0)>0
                   )""",
                telegram_id,
            )
        if not recent_activity:
            await pool().execute(
                """UPDATE x_linked_accounts
                   SET initial_check_pending=FALSE,verification_status='inactive_skipped',
                       verification_baseline_at=NOW(),updated_at=NOW(),
                       last_result='{"reason":"no_replies_in_last_3_days"}'::jsonb
                   WHERE telegram_id=$1""",
                telegram_id,
            )
            return
        tweet_ids = await _sample_tweet_ids(telegram_id, initial=initial, baseline=baseline)
        if not tweet_ids:
            await pool().execute(
                """UPDATE x_linked_accounts
                   SET initial_check_pending=FALSE,verification_status='inactive_skipped',
                       verification_baseline_at=NOW(),updated_at=NOW(),
                       last_result='{"reason":"no_subscription_replies_in_last_3_days"}'::jsonb
                   WHERE telegram_id=$1""",
                telegram_id,
            )
            return
        if len(tweet_ids) < 10:
            await pool().execute(
                """UPDATE x_linked_accounts
                   SET initial_check_pending=FALSE,verification_status='insufficient_sample',
                       verification_baseline_at=NOW(),updated_at=NOW(),
                       last_result=$2::jsonb
                   WHERE telegram_id=$1""",
                telegram_id, json.dumps({"sample_size": len(tweet_ids), "reason": "fewer_than_10_recent_links"}),
            )
            return
        current_username = await fetch_current_x_username(x_user_id)
        await pool().execute(
            "UPDATE x_linked_accounts SET x_username=$2,updated_at=NOW() WHERE telegram_id=$1",
            telegram_id, current_username,
        )
        username = html.escape(current_username)
        result = await _verify_sample(tweet_ids, x_user_id, current_username)
    except Exception as exc:
        logger.warning("[X_IDENTITY] Verification inconclusive for Telegram ID %s: %s", telegram_id, exc, exc_info=True)
        await pool().execute(
            """UPDATE x_linked_accounts
               SET initial_check_pending=$2,verification_status='verification_inconclusive',
                   next_check_at=$3,updated_at=NOW(),
                   last_result=$4::jsonb
               WHERE telegram_id=$1""",
            telegram_id, bool(initial), _next_daily_check(),
            __import__("json").dumps({"error": str(exc)[:500]}),
        )
        await _send_admin_alert(
            bot,
            "<b>Noyra X identity check inconclusive</b>\n\n"
            f"X account: @{username}\nTelegram ID: <code>{telegram_id}</code>\n"
            f"Reason: {html.escape(str(exc)[:500])}\n\nNo abuse decision was made.",
        )
        return

    if result.get("inconclusive"):
        await pool().execute(
            """UPDATE x_linked_accounts
               SET initial_check_pending=FALSE,verification_status='insufficient_sample',
                   verification_baseline_at=NOW(),next_check_at=NULL,
                   updated_at=NOW(),last_result=$2::jsonb
               WHERE telegram_id=$1""",
            telegram_id, json.dumps(result),
        )
        return

    if result["passed"]:
        await pool().execute(
            """UPDATE x_linked_accounts
               SET initial_check_pending=FALSE,verification_status='verified',
                   last_successful_verification_at=NOW(),verification_baseline_at=NOW(),
                   next_check_at=NULL,review_required=FALSE,updated_at=NOW(),last_result=$2::jsonb
               WHERE telegram_id=$1""",
            telegram_id, __import__("json").dumps(result),
        )
        logger.info("[X_IDENTITY] Verification passed for Telegram ID %s: %s/%s", telegram_id, result["matches"], result["sample_size"])
        return

    await pool().execute(
        """UPDATE x_linked_accounts
           SET initial_check_pending=FALSE,verification_status='review_required',
               next_check_at=NULL,review_required=TRUE,updated_at=NOW(),last_result=$2::jsonb
           WHERE telegram_id=$1""",
        telegram_id, __import__("json").dumps(result),
    )
    await _send_admin_alert(
        bot,
        "<b>Noyra X identity verification needs review</b>\n\n"
        f"X account: @{username}\nTelegram ID: <code>{telegram_id}</code>\n"
        f"Matched replies: <b>{result['matches']}/{result['sample_size']}</b>\n"
        f"Required: <b>{result['required']}</b>\n\n"
        "Possible multi-account activity. This is an alert for Super Admin review only; no automatic ban was applied.",
    )

async def x_identity_worker(bot) -> None:
    logger.info("[X_IDENTITY] Verification worker started")
    while True:
        try:
            # Queue one check for the next 01:00 UTC after the subscriber crosses
            # 200 subscription-credit replies since their verification baseline.
            await pool().execute(
                """UPDATE x_linked_accounts x
                   SET next_check_at=(date_trunc('day', NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day 1 hour') AT TIME ZONE 'UTC',
                       verification_status='scheduled',updated_at=NOW()
                   WHERE x.next_check_at IS NULL
                     AND x.initial_check_pending=FALSE
                     AND x.review_required=FALSE
                     AND EXISTS (
                       SELECT 1 FROM user_subscriptions us
                       WHERE us.telegram_id=x.telegram_id AND us.status='active' AND us.expires_at>NOW()
                     )
                     AND EXISTS (
                       SELECT 1 FROM delivered_replies recent
                       JOIN credit_ledger recent_cl ON recent_cl.reference='reply:'||recent.request_id
                       WHERE recent.telegram_id=x.telegram_id
                         AND recent.created_at>=NOW()-INTERVAL '3 days'
                         AND COALESCE((recent_cl.metadata->>'subscription_credits_used')::int,0)>0
                     )
                     AND (
                       SELECT COUNT(*)
                       FROM delivered_replies dr
                       JOIN credit_ledger cl ON cl.reference='reply:'||dr.request_id
                       WHERE dr.telegram_id=x.telegram_id
                         AND dr.created_at>COALESCE(x.verification_baseline_at,x.last_successful_verification_at,x.linked_at)
                         AND COALESCE((cl.metadata->>'subscription_credits_used')::int,0)>0
                     )>=200"""
            )
            initial_rows = await pool().fetch(
                """SELECT * FROM x_linked_accounts
                   WHERE initial_check_pending=TRUE
                     AND (next_check_at IS NULL OR next_check_at<=NOW())
                   ORDER BY linked_at LIMIT 5"""
            )
            for row in initial_rows:
                if await has_active_subscription(int(row["telegram_id"])):
                    await _run_verification(bot, dict(row), initial=True)
                else:
                    await pool().execute(
                        """UPDATE x_linked_accounts SET initial_check_pending=FALSE,
                           verification_status='linked',next_check_at=NULL,updated_at=NOW()
                           WHERE telegram_id=$1""",
                        int(row["telegram_id"]),
                    )
            due_rows = await pool().fetch(
                """SELECT * FROM x_linked_accounts
                   WHERE initial_check_pending=FALSE AND next_check_at<=NOW()
                     AND review_required=FALSE
                   ORDER BY next_check_at LIMIT 5"""
            )
            for row in due_rows:
                if await has_active_subscription(int(row["telegram_id"])):
                    await _run_verification(bot, dict(row), initial=False)
                else:
                    await pool().execute(
                        """UPDATE x_linked_accounts SET next_check_at=NULL,
                           verification_status='subscription_inactive',updated_at=NOW()
                           WHERE telegram_id=$1""",
                        int(row["telegram_id"]),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[X_IDENTITY] Verification worker pass failed")
        await asyncio.sleep(60)
