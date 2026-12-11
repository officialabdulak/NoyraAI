from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from aiogram.types import ChatPermissions

from ..config import get_settings
from ..db import pool
from ..twitter import parse_tweet_url

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS oaaketh_groups (
    chat_id BIGINT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    registered_by BIGINT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS oaaketh_members (
    chat_id BIGINT NOT NULL REFERENCES oaaketh_groups(chat_id) ON DELETE CASCADE,
    telegram_id BIGINT NOT NULL,
    telegram_username TEXT,
    display_name TEXT NOT NULL DEFAULT '',
    x_username TEXT NOT NULL,
    strikes INTEGER NOT NULL DEFAULT 0 CHECK (strikes >= 0),
    muted_until TIMESTAMPTZ,
    kicked_at TIMESTAMPTZ,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(chat_id, telegram_id),
    UNIQUE(chat_id, x_username)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_members_x_username
    ON oaaketh_members(chat_id, lower(x_username));
CREATE TABLE IF NOT EXISTS oaaketh_sessions (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL REFERENCES oaaketh_groups(chat_id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open','verifying','completed','verification_failed')),
    started_by BIGINT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_by BIGINT,
    ended_at TIMESTAMPTZ,
    selected_tweet_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    verification_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_oaaketh_one_open_session
    ON oaaketh_sessions(chat_id) WHERE status IN ('open','verifying');
CREATE TABLE IF NOT EXISTS oaaketh_submissions (
    id BIGSERIAL PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    telegram_id BIGINT NOT NULL,
    tweet_id TEXT NOT NULL,
    tweet_url TEXT NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(session_id, tweet_id)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_submissions_session
    ON oaaketh_submissions(session_id, submitted_at);
CREATE TABLE IF NOT EXISTS oaaketh_verification_results (
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    telegram_id BIGINT NOT NULL,
    tweet_id TEXT NOT NULL,
    x_username TEXT NOT NULL,
    engaged BOOLEAN NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(session_id, telegram_id, tweet_id)
);
CREATE TABLE IF NOT EXISTS oaaketh_offenses (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    telegram_id BIGINT NOT NULL,
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    offense_number INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('mute_7d','mute_14d','mute_30d')),
    missing_tweet_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(session_id, telegram_id)
);
"""

USERNAME_RE = re.compile(r"^@?([A-Za-z0-9_]{1,15})$")


def _should_enforce_action_submission_gate(available_other_links: int, required: int) -> bool:
    """Only enforce the earn-before-submit rule once enough other members' tasks exist."""
    return int(available_other_links or 0) >= int(required)


EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS oaaketh_x_identities (
    x_username TEXT PRIMARY KEY,
    telegram_id BIGINT NOT NULL UNIQUE,
    first_linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_oaaketh_x_identity_telegram
    ON oaaketh_x_identities(telegram_id);
CREATE TABLE IF NOT EXISTS oaaketh_action_links (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    topic_id BIGINT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('like','repost','follow')),
    owner_telegram_id BIGINT NOT NULL,
    x_username TEXT,
    url TEXT NOT NULL,
    tweet_id TEXT,
    bot_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(chat_id, kind, url)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_action_links_progress
    ON oaaketh_action_links(chat_id,kind,status,id);
-- Bot admins may publish repeated tasks; duplicate prevention is enforced in code for members only.
ALTER TABLE oaaketh_action_links
    DROP CONSTRAINT IF EXISTS oaaketh_action_links_chat_id_kind_url_key;
CREATE INDEX IF NOT EXISTS ix_oaaketh_action_links_duplicate_lookup
    ON oaaketh_action_links(chat_id,kind,url);
CREATE TABLE IF NOT EXISTS oaaketh_action_completions (
    action_id BIGINT NOT NULL REFERENCES oaaketh_action_links(id) ON DELETE CASCADE,
    telegram_id BIGINT NOT NULL,
    completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(action_id,telegram_id)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_action_completions_user
    ON oaaketh_action_completions(telegram_id,completed_at);
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_open BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_closes_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS scheduled_end_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS schedule_key TEXT;
ALTER TABLE oaaketh_offenses
    ADD COLUMN IF NOT EXISTS applied_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS done_prompt_message_id BIGINT;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS done_prompt_claimed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_links_exported_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_closed_notice_sent_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_links_export_claimed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions
    ADD COLUMN IF NOT EXISTS submission_closed_notice_claimed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS verification_claimed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS verification_retry_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS verification_completed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS daily_topic_open_claimed_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS daily_topic_open_notice_sent_at TIMESTAMPTZ;
-- Existing closed scheduled sessions have already been announced by the
-- previous in-memory scheduler; persist that fact across future restarts.
UPDATE oaaketh_sessions
SET submission_links_exported_at=COALESCE(submission_links_exported_at,NOW()),
    submission_closed_notice_sent_at=COALESCE(submission_closed_notice_sent_at,NOW())
WHERE schedule_key IS NOT NULL AND submission_open=FALSE;
CREATE TABLE IF NOT EXISTS oaaketh_session_done_confirmations (
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    telegram_id BIGINT NOT NULL,
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY(session_id, telegram_id)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_session_done_confirmations_chat
    ON oaaketh_session_done_confirmations(chat_id, session_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_oaaketh_scheduled_session
    ON oaaketh_sessions(chat_id,schedule_key) WHERE schedule_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS oaaketh_sanction_repairs (
    repair_key TEXT PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS oaaketh_audit_log (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    actor_telegram_id BIGINT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_audit_entity
    ON oaaketh_audit_log(entity_type, entity_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_oaaketh_audit_created
    ON oaaketh_audit_log(created_at DESC);
CREATE TABLE IF NOT EXISTS oaaketh_admin_pending (
    telegram_id BIGINT PRIMARY KEY,
    pending_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS oaaketh_runtime_state (
    state_key TEXT PRIMARY KEY,
    state_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS oaaketh_admins (
    telegram_id BIGINT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('owner','admin')),
    added_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE oaaketh_members ALTER COLUMN x_username DROP NOT NULL;
ALTER TABLE oaaketh_members ADD COLUMN IF NOT EXISTS is_exempt BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE oaaketh_offenses DROP CONSTRAINT IF EXISTS oaaketh_offenses_action_check;
UPDATE oaaketh_offenses SET action='mute_30d' WHERE action='kick';
ALTER TABLE oaaketh_offenses ADD CONSTRAINT oaaketh_offenses_action_check CHECK (action IN ('mute_7d','mute_14d','mute_30d'));
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS checking_started_notice_sent_at TIMESTAMPTZ;
ALTER TABLE oaaketh_sessions ADD COLUMN IF NOT EXISTS checking_started_notice_claimed_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS oaaketh_vips (
    telegram_id BIGINT PRIMARY KEY,
    telegram_username TEXT,
    display_name TEXT NOT NULL DEFAULT '',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    activated_by BIGINT NOT NULL,
    activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_vips_active ON oaaketh_vips(active,telegram_id);
CREATE TABLE IF NOT EXISTS oaaketh_vip_submissions (
    id BIGSERIAL PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES oaaketh_sessions(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    telegram_id BIGINT NOT NULL REFERENCES oaaketh_vips(telegram_id),
    tweet_id TEXT NOT NULL,
    tweet_url TEXT NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(session_id,tweet_id)
);
CREATE INDEX IF NOT EXISTS ix_oaaketh_vip_submissions_session
ON oaaketh_vip_submissions(session_id,id);

"""



SESSION_LINK_LIMIT = 200
VIP_LIMIT = 15


async def list_oaaketh_vips() -> list[dict[str, Any]]:
    rows = await pool().fetch(
        """SELECT telegram_id,telegram_username,display_name,activated_at
           FROM oaaketh_vips WHERE active=TRUE ORDER BY activated_at,telegram_id"""
    )
    return [dict(row) for row in rows]


async def count_oaaketh_vips() -> int:
    return int(await pool().fetchval("SELECT COUNT(*) FROM oaaketh_vips WHERE active=TRUE") or 0)


async def is_oaaketh_vip(telegram_id: int) -> bool:
    return bool(await pool().fetchval(
        "SELECT EXISTS(SELECT 1 FROM oaaketh_vips WHERE telegram_id=$1 AND active=TRUE)",
        int(telegram_id),
    ))


async def add_oaaketh_vip(
    telegram_id: int, activated_by: int,
    telegram_username: str | None = None, display_name: str = "",
) -> bool:
    target_id = int(telegram_id)
    if target_id <= 0:
        raise ValueError("Send a valid Telegram user ID.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('oaaketh-vip-membership'))")
            existing = await conn.fetchrow(
                "SELECT active FROM oaaketh_vips WHERE telegram_id=$1 FOR UPDATE", target_id
            )
            if existing and bool(existing["active"]):
                raise ValueError("This Telegram account is already a VIP.")
            count = int(await conn.fetchval(
                "SELECT COUNT(*) FROM oaaketh_vips WHERE active=TRUE"
            ) or 0)
            if count >= VIP_LIMIT:
                raise ValueError("The VIP limit is 15 active members. Remove a VIP before adding another.")
            await conn.execute(
                """INSERT INTO oaaketh_vips
                     (telegram_id,telegram_username,display_name,active,activated_by,activated_at,deactivated_at)
                   VALUES($1,$2,$3,TRUE,$4,NOW(),NULL)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                     telegram_username=EXCLUDED.telegram_username,
                     display_name=EXCLUDED.display_name,
                     active=TRUE,activated_by=EXCLUDED.activated_by,
                     activated_at=NOW(),deactivated_at=NULL""",
                target_id, telegram_username, str(display_name or "")[:200], int(activated_by),
            )
    await record_oaaketh_event(
        "vip.activated", "vip", target_id, actor_telegram_id=int(activated_by),
        payload={"telegram_username": telegram_username, "display_name": str(display_name or "")[:200]},
    )
    return True


async def remove_oaaketh_vip(telegram_id: int, removed_by: int) -> bool:
    changed = await pool().fetchval(
        """UPDATE oaaketh_vips SET active=FALSE,deactivated_at=NOW()
           WHERE telegram_id=$1 AND active=TRUE RETURNING telegram_id""",
        int(telegram_id),
    )
    if changed is not None:
        await record_oaaketh_event(
            "vip.deactivated", "vip", int(telegram_id), actor_telegram_id=int(removed_by),
        )
        return True
    return False


async def add_oaaketh_vip_submission(
    chat_id: int, telegram_id: int, url: str,
) -> int:
    parsed = parse_tweet_url(url)
    if not parsed:
        raise ValueError("Send one valid X post link.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            vip = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM oaaketh_vips WHERE telegram_id=$1 AND active=TRUE)",
                int(telegram_id),
            )
            if not vip:
                raise ValueError("This account is not an active VIP.")
            session = await conn.fetchrow(
                """SELECT id,submission_closes_at FROM oaaketh_sessions
                   WHERE chat_id=$1 AND status='open' AND submission_open=TRUE
                   ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                int(chat_id),
            )
            if not session or (
                session["submission_closes_at"]
                and session["submission_closes_at"] <= datetime.now(timezone.utc)
            ):
                raise ValueError("Daily Engage is closed. VIP links can only be submitted during its five-minute opening window.")
            session_link_count = int(await conn.fetchval(
                """SELECT
                     (SELECT COUNT(*) FROM oaaketh_submissions WHERE session_id=$1) +
                     (SELECT COUNT(*) FROM oaaketh_vip_submissions WHERE session_id=$1)""",
                int(session["id"]),
            ) or 0)
            if session_link_count >= SESSION_LINK_LIMIT:
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET submission_open=FALSE,submission_closes_at=NOW()
                       WHERE id=$1""",
                    int(session["id"]),
                )
                raise ValueError("This Daily Engage session has reached its 200-link limit. Submissions are now closed.")
            row_id = await conn.fetchval(
                """INSERT INTO oaaketh_vip_submissions
                     (session_id,chat_id,telegram_id,tweet_id,tweet_url)
                   VALUES($1,$2,$3,$4,$5)
                   ON CONFLICT(session_id,tweet_id) DO NOTHING RETURNING id""",
                int(session["id"]), int(chat_id), int(telegram_id), str(parsed.tweet_id), str(parsed.url),
            )
            if row_id is None:
                raise ValueError("That VIP link has already been submitted for this session.")
            count = session_link_count + 1
            if count >= SESSION_LINK_LIMIT:
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET submission_open=FALSE,submission_closes_at=NOW()
                       WHERE id=$1""",
                    int(session["id"]),
                )
    await record_oaaketh_event(
        "vip.link_submitted", "vip_submission", row_id,
        actor_telegram_id=int(telegram_id),
        payload={"chat_id": int(chat_id), "session_id": int(session["id"]), "tweet_id": str(parsed.tweet_id)},
    )
    return int(row_id)


async def remove_oaaketh_vip_submission(submission_id: int) -> None:
    await pool().execute("DELETE FROM oaaketh_vip_submissions WHERE id=$1", int(submission_id))


def select_priority_submissions(
    vip_submissions: list[Any], member_submissions: list[Any], limit: int = 5,
) -> list[Any]:
    """Use VIP targets first, then regular member targets, up to the fixed check limit."""
    selected: list[Any] = []
    seen: set[str] = set()
    for row in [*vip_submissions, *member_submissions]:
        tweet_id = str(row["tweet_id"])
        if tweet_id in seen:
            continue
        selected.append(row)
        seen.add(tweet_id)
        if len(selected) >= max(0, int(limit)):
            break
    return selected


async def ensure_schema() -> None:
    async with pool().acquire() as conn:
        await conn.execute(SCHEMA)
        await conn.execute(EXTRA_SCHEMA)
        for owner_id in get_settings().super_admin_ids:
            await conn.execute(
                """INSERT INTO oaaketh_admins(telegram_id,role,added_by)
                   VALUES($1,'owner',$1) ON CONFLICT(telegram_id) DO UPDATE SET role='owner'""",
                int(owner_id),
            )
        # Backfill legacy per-group identity rows into the global identity map.
        # Conflicting legacy rows are deliberately not overwritten.
        await conn.execute(
            """INSERT INTO oaaketh_x_identities(x_username,telegram_id,first_linked_at)
               SELECT DISTINCT ON (telegram_id) lower(x_username),telegram_id,joined_at
               FROM oaaketh_members
               WHERE x_username IS NOT NULL AND x_username <> ''
               ORDER BY telegram_id,joined_at
               ON CONFLICT(x_username) DO NOTHING"""
        )


def build_member_verification_results(
    submissions: list[Any],
    participants: list[Any],
    checks: dict[str, set[str]],
) -> list[dict[str, Any]]:
    """Require each participant to reply to every other member's submitted post."""
    results: list[dict[str, Any]] = []
    for member in participants:
        telegram_id = int(member["telegram_id"])
        username = str(member["x_username"]).strip().lower()
        missing = [
            str(submission["tweet_id"])
            for submission in submissions
            if int(submission["telegram_id"]) != telegram_id
            and username not in checks.get(str(submission["tweet_id"]), set())
        ]
        results.append({
            "telegram_id": telegram_id,
            "username": username,
            "display_name": str(member["display_name"] or ""),
            "missing": missing,
            "passed": not missing,
        })
    return results


def normalize_x_username(value: str) -> str:
    match = USERNAME_RE.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError("Send a valid X username, for example abdoul.")
    return match.group(1).lower()


async def register_group(chat_id: int, title: str, admin_id: int) -> None:
    await pool().execute(
        """INSERT INTO oaaketh_groups(chat_id,title,registered_by)
           VALUES($1,$2,$3)
           ON CONFLICT(chat_id) DO UPDATE
           SET title=EXCLUDED.title,enabled=TRUE,updated_at=NOW()""",
        int(chat_id), str(title or "")[:255], int(admin_id),
    )
    await record_oaaketh_event(
        "group.registered", "group", chat_id, actor_telegram_id=admin_id,
        payload={"title": str(title or "")[:255]},
    )


async def group_is_enabled(chat_id: int) -> bool:
    return bool(await pool().fetchval(
        "SELECT enabled FROM oaaketh_groups WHERE chat_id=$1", int(chat_id)
    ))


async def set_member_x(
    chat_id: int,
    telegram_id: int,
    x_username: str,
    telegram_username: str | None,
    display_name: str,
) -> str:
    clean = normalize_x_username(x_username)
    await pool().execute(
        """INSERT INTO oaaketh_members
             (chat_id,telegram_id,telegram_username,display_name,x_username)
           VALUES($1,$2,$3,$4,$5)
           ON CONFLICT(chat_id,telegram_id) DO UPDATE SET
             telegram_username=EXCLUDED.telegram_username,
             display_name=EXCLUDED.display_name,
             x_username=EXCLUDED.x_username,
             updated_at=NOW()""",
        int(chat_id), int(telegram_id), telegram_username, str(display_name or "")[:200], clean,
    )
    await record_oaaketh_event(
        "member.x_identity_updated", "member", f"{chat_id}:{telegram_id}",
        actor_telegram_id=telegram_id,
        payload={"chat_id": int(chat_id), "x_username": clean},
    )
    return clean


async def start_session(chat_id: int, admin_id: int) -> int:
    async with pool().acquire() as conn:
        async with conn.transaction():
            group = await conn.fetchrow(
                "SELECT enabled FROM oaaketh_groups WHERE chat_id=$1 FOR UPDATE", int(chat_id)
            )
            if not group or not group["enabled"]:
                raise ValueError("This group is not registered. An admin must run /oaaketh_register first.")
            existing = await conn.fetchval(
                "SELECT id FROM oaaketh_sessions WHERE chat_id=$1 AND status IN ('open','verifying')",
                int(chat_id),
            )
            if existing:
                raise ValueError("A session is already open or being verified.")
            session_id = await conn.fetchval(
                """INSERT INTO oaaketh_sessions(chat_id,started_by)
                   VALUES($1,$2) RETURNING id""",
                int(chat_id), int(admin_id),
            )
            await conn.execute(
                """INSERT INTO oaaketh_audit_log(event_type,entity_type,entity_id,actor_telegram_id,payload)
                   VALUES('session.started','session',$1,$2,$3::jsonb)""",
                str(session_id), int(admin_id),
                json.dumps({"chat_id": int(chat_id)}, separators=(",", ":")),
            )
            return int(session_id)


async def add_submission(
    chat_id: int, telegram_id: int, url: str,
    telegram_username: str | None = None, display_name: str = "",
    is_exempt: bool = False,
) -> tuple[bool, int]:
    parsed = parse_tweet_url(url)
    if not parsed:
        raise ValueError("I couldn't recognize that X post link.")
    if not parsed.username:
        raise ValueError("Use a post URL containing its author's X username (x.com/username/status/ID).")
    async with pool().acquire() as conn:
        async with conn.transaction():
            session = await conn.fetchrow(
                """SELECT id,submission_open,submission_closes_at
                   FROM oaaketh_sessions
                   WHERE chat_id=$1 AND status='open'
                   ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                int(chat_id),
            )
            if not session or not session["submission_open"]:
                raise ValueError("Daily Engage is closed. Keep engaging in Likes and Reposts.")
            if session["submission_closes_at"] and session["submission_closes_at"] <= datetime.now(timezone.utc):
                await conn.execute(
                    "UPDATE oaaketh_sessions SET submission_open=FALSE WHERE id=$1",
                    int(session["id"]),
                )
                raise ValueError("The five-minute Daily Engage submission window has closed.")
            # Count regular and VIP links together. Locking the session row serializes
            # both submission paths, so the 200-link cap cannot be exceeded by races.
            session_link_count = int(await conn.fetchval(
                """SELECT
                     (SELECT COUNT(*) FROM oaaketh_submissions WHERE session_id=$1) +
                     (SELECT COUNT(*) FROM oaaketh_vip_submissions WHERE session_id=$1)""",
                int(session["id"]),
            ) or 0)
            if session_link_count >= SESSION_LINK_LIMIT:
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET submission_open=FALSE,submission_closes_at=NOW()
                       WHERE id=$1""",
                    int(session["id"]),
                )
                raise ValueError("This Daily Engage session has reached its 200-link limit. Submissions are now closed.")
            # The session row is locked above, so this check and the insert below
            # are serialized per group. A member gets exactly one link per session.
            already_submitted = await conn.fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM oaaketh_submissions
                     WHERE session_id=$1 AND telegram_id=$2
                   )""",
                int(session["id"]), int(telegram_id),
            )
            if already_submitted:
                raise ValueError("You have already submitted your link for this Daily Engage session. One link per session is allowed.")
            if is_exempt:
                await conn.execute(
                    """INSERT INTO oaaketh_members
                         (chat_id,telegram_id,telegram_username,display_name,x_username,is_exempt)
                       VALUES($1,$2,$3,$4,NULL,TRUE)
                       ON CONFLICT(chat_id,telegram_id) DO UPDATE SET
                         telegram_username=EXCLUDED.telegram_username,
                         display_name=EXCLUDED.display_name,is_exempt=TRUE,updated_at=NOW()""",
                    int(chat_id), int(telegram_id), telegram_username, str(display_name or "")[:200],
                )
            else:
                await link_identity(
                    conn, chat_id, telegram_id, parsed.username,
                    telegram_username, display_name,
                )
            inserted = await conn.fetchval(
                """INSERT INTO oaaketh_submissions(session_id,chat_id,telegram_id,tweet_id,tweet_url)
                   VALUES($1,$2,$3,$4,$5)
                   ON CONFLICT(session_id,tweet_id) DO NOTHING
                   RETURNING id""",
                int(session["id"]), int(chat_id), int(telegram_id), parsed.tweet_id, parsed.url,
            )
            if not inserted:
                raise ValueError("That X post has already been submitted for this session.")
            count = await conn.fetchval(
                """SELECT
                     (SELECT COUNT(*) FROM oaaketh_submissions WHERE session_id=$1) +
                     (SELECT COUNT(*) FROM oaaketh_vip_submissions WHERE session_id=$1)""",
                int(session["id"]),
            )
            if int(count or 0) >= SESSION_LINK_LIMIT:
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET submission_open=FALSE,submission_closes_at=NOW()
                       WHERE id=$1""",
                    int(session["id"]),
                )
            await conn.execute(
                """INSERT INTO oaaketh_audit_log(event_type,entity_type,entity_id,actor_telegram_id,payload)
                   VALUES('submission.created','session',$1,$2,$3::jsonb)""",
                str(session["id"]), int(telegram_id),
                json.dumps({"chat_id": int(chat_id), "tweet_id": parsed.tweet_id, "submission_count": int(count or 0)}, separators=(",", ":")),
            )
            return True, int(count or 0)


def _reply_username(reply: dict[str, Any]) -> str:
    author = reply.get("author") or reply.get("user") or {}
    value = (
        reply.get("username") or reply.get("userName") or reply.get("author_username")
        or (author.get("userName") if isinstance(author, dict) else None)
        or (author.get("username") if isinstance(author, dict) else None)
        or (author.get("screen_name") if isinstance(author, dict) else None)
        or ""
    )
    return str(value).strip().lstrip("@").lower()


class TwitterRepliesClient:
    def __init__(self) -> None:
        settings = get_settings()
        self.api_key = str(settings.TWITTERAPI_IO_API_KEY or "").strip()
        self.base_url = str(settings.TWITTERAPI_IO_BASE_URL or "https://api.twitterapi.io").rstrip("/")

    async def find_engagers(
        self, tweet_id: str, usernames: set[str], since: datetime, until: datetime
    ) -> set[str]:
        if not self.api_key:
            raise RuntimeError("TwitterAPI.io API key is not configured in Noyra's encrypted settings.")
        found: set[str] = set()
        cursor = ""
        since_ts = int(since.timestamp())
        until_ts = int(until.timestamp())
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10)) as client:
            # The documented endpoint supports time bounds and cursor pagination.
            # Stop as soon as every expected account is found to avoid unnecessary pages.
            for _ in range(500):
                response = await client.get(
                    f"{self.base_url}/twitter/tweet/replies",
                    headers={"X-API-Key": self.api_key},
                    params={
                        "tweetId": str(tweet_id),
                        "sinceTime": since_ts,
                        "untilTime": until_ts,
                        "cursor": cursor,
                    },
                )
                response.raise_for_status()
                data = response.json()
                if str(data.get("status", "success")).lower() != "success":
                    raise RuntimeError(str(data.get("msg") or "TwitterAPI.io reply lookup failed."))
                replies = data.get("tweets") or []
                for reply in replies:
                    if isinstance(reply, dict):
                        username = _reply_username(reply)
                        if username in usernames:
                            found.add(username)
                if usernames.issubset(found):
                    break
                if not data.get("has_next_page"):
                    break
                next_cursor = str(data.get("next_cursor") or "")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        return found


async def finish_session(chat_id: int, admin_id: int, bot, session_id: int | None = None) -> dict[str, Any]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            session = await conn.fetchrow(
                """SELECT * FROM oaaketh_sessions
                   WHERE chat_id=$1 AND status IN ('open','verification_failed','verifying')
                     AND ($2::bigint IS NULL OR id=$2)
                   ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END,id DESC
                   LIMIT 1 FOR UPDATE""",
                int(chat_id), session_id,
            )
            if not session:
                raise ValueError("There is no open session or failed verification to finish.")
            submissions = await conn.fetch(
                """SELECT s.tweet_id,s.tweet_url,s.telegram_id,m.x_username
                   FROM oaaketh_submissions s
                   JOIN oaaketh_members m
                     ON m.chat_id=s.chat_id AND m.telegram_id=s.telegram_id
                   WHERE s.session_id=$1
                     AND NOT EXISTS (
                       SELECT 1 FROM oaaketh_vips vip
                       WHERE vip.telegram_id=s.telegram_id AND vip.active=TRUE
                     )
                   ORDER BY s.id""",
                int(session["id"]),
            )
            vip_submissions = await conn.fetch(
                """SELECT v.tweet_id,v.tweet_url,v.telegram_id,NULL::text AS x_username
                   FROM oaaketh_vip_submissions v
                   WHERE v.session_id=$1 ORDER BY v.id""",
                int(session["id"]),
            )
            participants = await conn.fetch(
                """SELECT DISTINCT m.telegram_id,m.x_username,m.display_name
                   FROM oaaketh_submissions s
                   JOIN oaaketh_members m
                     ON m.chat_id=s.chat_id AND m.telegram_id=s.telegram_id
                   WHERE s.session_id=$1 AND NOT m.is_exempt
                     AND NOT EXISTS (
                       SELECT 1 FROM oaaketh_vips vip
                       WHERE vip.telegram_id=m.telegram_id AND vip.active=TRUE
                     )""",
                int(session["id"]),
            )
            session_id = int(session["id"])
            if not (submissions or vip_submissions) or not participants:
                ended_at = session["scheduled_end_at"] or datetime.now(timezone.utc)
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET status='completed',ended_by=$2,ended_at=$3,selected_tweet_ids='[]'::jsonb
                       WHERE id=$1""",
                    session_id, int(admin_id), ended_at,
                )
                return {
                    "session_id": session_id,
                    "checked_links": [],
                    "participants": [],
                    "passed": 0,
                    "failed": 0,
                }
            started_at = session["started_at"]
            if str(session["status"]) == "open":
                ended_at = session["scheduled_end_at"] or datetime.now(timezone.utc)
                # Daily Engage is reciprocal: verify every submitted link,
                # not a random sample. Each author is excluded from their own post.
                checked_submissions = select_priority_submissions(vip_submissions, submissions, limit=5)
                selected_ids = [str(row["tweet_id"]) for row in checked_submissions]
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET status='verifying',ended_by=$2,ended_at=$3,selected_tweet_ids=$4::jsonb
                       WHERE id=$1""",
                    session_id, int(admin_id), ended_at, json.dumps(selected_ids),
                )
            else:
                # A session may be retried after an older five-link verification
                # was interrupted. Expand it to the complete saved submission set.
                checked_submissions = select_priority_submissions(vip_submissions, submissions, limit=5)
                selected_ids = [str(row["tweet_id"]) for row in checked_submissions]
                if not checked_submissions or not session["ended_at"]:
                    raise RuntimeError("The saved verification link list is incomplete; no punishment was applied.")
                ended_at = session["ended_at"]
                await conn.execute(
                    """UPDATE oaaketh_sessions
                       SET status='verifying',ended_by=$2,selected_tweet_ids=$3::jsonb
                       WHERE id=$1""",
                    session_id, int(admin_id), json.dumps(selected_ids),
                )

    eligible_participants = []
    for member in participants:
        try:
            telegram_member = await bot.get_chat_member(chat_id=int(chat_id), user_id=int(member["telegram_id"]))
            if str(telegram_member.status) in {"creator", "administrator"}:
                await pool().execute(
                    "UPDATE oaaketh_members SET is_exempt=TRUE,updated_at=NOW() WHERE chat_id=$1 AND telegram_id=$2",
                    int(chat_id), int(member["telegram_id"]),
                )
                continue
        except Exception:
            logger.warning("[OAAKETH] Could not confirm Telegram role for %s in %s; excluding from sanctions", member["telegram_id"], chat_id, exc_info=True)
            continue
        eligible_participants.append(member)
    participants = eligible_participants
    if not participants:
        await pool().execute("UPDATE oaaketh_sessions SET status='completed' WHERE id=$1", int(session_id))
        return {"session_id": int(session_id), "checked_links": [{"tweet_id": str(row["tweet_id"]), "url": str(row["tweet_url"])} for row in checked_submissions], "participants": [], "passed": 0, "failed": 0}

    expected = {str(row["x_username"]).lower() for row in participants if row["x_username"]}
    if not expected:
        raise RuntimeError("No participants have a registered X username.")
    client = TwitterRepliesClient()
    checks: dict[str, set[str]] = {}

    async def check_submitted_link(submission):
        tweet_id = str(submission["tweet_id"])
        owner_id = int(submission["telegram_id"])
        # Never expect an author to reply to their own submitted post.
        expected_for_link = {
            str(member["x_username"]).lower()
            for member in participants
            if int(member["telegram_id"]) != owner_id and member["x_username"]
        }
        if not expected_for_link:
            return tweet_id, set()
        return tweet_id, await client.find_engagers(
            tweet_id, expected_for_link, started_at, ended_at
        )

    try:
        # A small concurrency cap keeps large sessions practical without
        # flooding the replies API.
        semaphore = asyncio.Semaphore(5)

        async def bounded_check(submission):
            async with semaphore:
                return await check_submitted_link(submission)

        checked = await asyncio.gather(*(bounded_check(row) for row in checked_submissions))
        checks = dict(checked)
    except Exception as exc:
        logger.exception("[OAAKETH] Verification failed for session %s", session_id)
        await pool().execute(
            """UPDATE oaaketh_sessions SET status='verification_failed',verification_error=$2
               WHERE id=$1""",
            session_id, str(exc)[:500],
        )
        raise RuntimeError(
            "Verification could not be completed. Nobody was punished; an admin can retry after fixing the API issue."
        ) from None

    results = build_member_verification_results(checked_submissions, participants, checks)

    async with pool().acquire() as conn:
        async with conn.transaction():
            for submission in checked_submissions:
                tweet_id = str(submission["tweet_id"])
                owner_id = int(submission["telegram_id"])
                engagers = checks.get(tweet_id, set())
                for member in participants:
                    if int(member["telegram_id"]) == owner_id:
                        continue
                    username = str(member["x_username"]).lower()
                    await conn.execute(
                        """INSERT INTO oaaketh_verification_results
                             (session_id,chat_id,telegram_id,tweet_id,x_username,engaged)
                           VALUES($1,$2,$3,$4,$5,$6)
                           ON CONFLICT(session_id,telegram_id,tweet_id) DO UPDATE
                           SET engaged=EXCLUDED.engaged,checked_at=NOW()""",
                        session_id, int(chat_id), int(member["telegram_id"]),
                        tweet_id, username, username in engagers,
                    )
            for result in results:
                if result["passed"]:
                    continue
                row = await conn.fetchrow(
                    """UPDATE oaaketh_members SET strikes=strikes+1,updated_at=NOW()
                       WHERE chat_id=$1 AND telegram_id=$2
                       RETURNING strikes""",
                    int(chat_id), result["telegram_id"],
                )
                offense = int(row["strikes"])
                action = "mute_7d" if offense == 1 else "mute_14d" if offense == 2 else "mute_30d"
                await conn.execute(
                    """INSERT INTO oaaketh_offenses
                         (chat_id,telegram_id,session_id,offense_number,action,missing_tweet_ids)
                       VALUES($1,$2,$3,$4,$5,$6::jsonb)
                       ON CONFLICT(session_id,telegram_id) DO NOTHING""",
                    int(chat_id), result["telegram_id"], session_id, offense,
                    action, json.dumps(result["missing"]),
                )
            await conn.execute(
                "UPDATE oaaketh_sessions SET status='completed' WHERE id=$1", session_id
            )

    for result in results:
        if result["passed"]:
            continue
        offense = await pool().fetchval(
            "SELECT offense_number FROM oaaketh_offenses WHERE session_id=$1 AND telegram_id=$2",
            session_id, result["telegram_id"],
        )
        if offense is None:
            continue
        try:
            if int(offense) == 1:
                until = datetime.now(timezone.utc) + timedelta(days=7)
                await bot.restrict_chat_member(
                    chat_id=int(chat_id), user_id=result["telegram_id"],
                    permissions=ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False, can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False),
                    until_date=until,
                )
                await pool().execute(
                    """UPDATE oaaketh_members SET muted_until=$3,updated_at=NOW()
                       WHERE chat_id=$1 AND telegram_id=$2""",
                    int(chat_id), result["telegram_id"], until,
                )
            elif int(offense) == 2:
                until = datetime.now(timezone.utc) + timedelta(days=14)
                await bot.restrict_chat_member(
                    chat_id=int(chat_id), user_id=result["telegram_id"],
                    permissions=ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False, can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False),
                    until_date=until,
                )
                await pool().execute(
                    """UPDATE oaaketh_members SET muted_until=$3,updated_at=NOW()
                       WHERE chat_id=$1 AND telegram_id=$2""",
                    int(chat_id), result["telegram_id"], until,
                )
            else:
                until = datetime.now(timezone.utc) + timedelta(days=30)
                await bot.restrict_chat_member(
                    chat_id=int(chat_id), user_id=result["telegram_id"],
                    permissions=ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False, can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False),
                    until_date=until,
                )
                await pool().execute(
                    """UPDATE oaaketh_members SET muted_until=$3,updated_at=NOW()
                       WHERE chat_id=$1 AND telegram_id=$2""",
                    int(chat_id), result["telegram_id"], until,
                )
            await pool().execute(
                "UPDATE oaaketh_offenses SET applied_at=NOW() WHERE session_id=$1 AND telegram_id=$2",
                session_id, result["telegram_id"],
            )
        except Exception:
            logger.exception(
                "[OAAKETH] Could not apply offense %s to member %s in chat %s",
                offense, result["telegram_id"], chat_id,
            )

    for result in results:
        if result["passed"]:
            continue
        offense_row = await pool().fetchrow(
            "SELECT offense_number,action,applied_at FROM oaaketh_offenses WHERE session_id=$1 AND telegram_id=$2",
            session_id, result["telegram_id"],
        )
        if offense_row:
            result["offense_number"] = int(offense_row["offense_number"])
            result["action"] = str(offense_row["action"]) if offense_row["applied_at"] else f"{offense_row['action']} (pending Telegram action)"

    return {
        "session_id": session_id,
        "checked_links": [{"tweet_id": str(row["tweet_id"]), "url": str(row["tweet_url"])} for row in checked_submissions],
        "participants": results,
        "passed": sum(1 for item in results if item["passed"]),
        "failed": sum(1 for item in results if not item["passed"]),
    }


async def clear_false_self_link_offenses(bot) -> int:
    """Remove false offenses from any session when every missing link is the member's own post."""
    false_rows = await pool().fetch(
        """SELECT offense.id,offense.chat_id,offense.telegram_id,offense.session_id,
                  offense.offense_number,offense.action,offense.applied_at,
                  offense.created_at,member.x_username
           FROM oaaketh_offenses offense
           JOIN oaaketh_members member
             ON member.chat_id=offense.chat_id AND member.telegram_id=offense.telegram_id
           WHERE jsonb_typeof(offense.missing_tweet_ids)='array'
             AND jsonb_array_length(offense.missing_tweet_ids)>0
             AND NOT EXISTS (
                 SELECT 1
                 FROM jsonb_array_elements_text(offense.missing_tweet_ids) AS missing(tweet_id)
                 WHERE NOT EXISTS (
                     SELECT 1
                     FROM oaaketh_submissions own
                     WHERE own.session_id=offense.session_id
                       AND own.chat_id=offense.chat_id
                       AND own.telegram_id=offense.telegram_id
                       AND own.tweet_id=missing.tweet_id
                 )
             )
           ORDER BY offense.chat_id,offense.telegram_id,offense.created_at"""
    )
    if not false_rows:
        return 0

    grouped: dict[tuple[int, int], list[Any]] = {}
    for row in false_rows:
        key = (int(row["chat_id"]), int(row["telegram_id"]))
        grouped.setdefault(key, []).append(row)

    repaired = 0
    for (chat_id, telegram_id), offenses in grouped.items():
        false_ids = [int(row["id"]) for row in offenses]
        false_mute_is_active = any(
            row["applied_at"] is not None
            and str(row["action"]) in {"mute_7d", "mute_14d", "mute_30d"}
            and row["created_at"] + timedelta(
                days=7 if str(row["action"]) == "mute_7d" else 14 if str(row["action"]) == "mute_14d" else 30
            ) > datetime.now(timezone.utc)
            for row in offenses
        )
        other_active_mute = await pool().fetchval(
            """SELECT EXISTS(
                 SELECT 1 FROM oaaketh_offenses
                 WHERE chat_id=$1 AND telegram_id=$2
                   AND NOT (id=ANY($3::bigint[]))
                   AND applied_at IS NOT NULL
                   AND (
                     (action='mute_7d' AND created_at + INTERVAL '7 days' > NOW())
                     OR (action='mute_14d' AND created_at + INTERVAL '14 days' > NOW())
                      OR (action='mute_30d' AND created_at + INTERVAL '30 days' > NOW())
                   )
               )""",
            chat_id, telegram_id, false_ids,
        )

        # Lift only a currently active mute known to have come from a false
        # self-link offense. Preserve any separate valid active mute.
        if false_mute_is_active and not other_active_mute:
            try:
                await bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=telegram_id,
                    permissions=ChatPermissions(
                        can_send_messages=True,
                        can_send_audios=True,
                        can_send_documents=True,
                        can_send_photos=True,
                        can_send_videos=True,
                        can_send_video_notes=True,
                        can_send_voice_notes=True,
                        can_send_polls=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True,
                    ),
                )
            except Exception:
                logger.exception(
                    "[OAAKETH] Could not lift false self-link mute for member %s in chat %s; cleanup will retry",
                    telegram_id, chat_id,
                )
                continue

        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM oaaketh_offenses WHERE id=ANY($1::bigint[])",
                    false_ids,
                )
                # A member's own post must never have a verification row,
                # regardless of which session created the old record.
                removed_own_rows = await conn.fetchval(
                    """WITH removed AS (
                         DELETE FROM oaaketh_verification_results result
                         USING oaaketh_submissions own
                         WHERE result.chat_id=$1
                           AND result.telegram_id=$2
                           AND result.session_id=own.session_id
                           AND result.chat_id=own.chat_id
                           AND result.telegram_id=own.telegram_id
                           AND result.tweet_id=own.tweet_id
                         RETURNING 1
                       )
                       SELECT COUNT(*) FROM removed""",
                    chat_id, telegram_id,
                )
                await conn.execute(
                    """UPDATE oaaketh_members
                       SET strikes=(
                             SELECT COUNT(*) FROM oaaketh_offenses
                             WHERE chat_id=$1 AND telegram_id=$2
                           ),
                           muted_until=(
                             SELECT MAX(
                               created_at + CASE action
                                 WHEN 'mute_7d' THEN INTERVAL '7 days'
                                 WHEN 'mute_14d' THEN INTERVAL '14 days'
                               END
                             )
                             FROM oaaketh_offenses
                             WHERE chat_id=$1 AND telegram_id=$2
                               AND applied_at IS NOT NULL
                               AND action IN ('mute_7d','mute_14d','mute_30d')
                               AND (
                                 (action='mute_7d' AND created_at + INTERVAL '7 days' > NOW())
                                 OR (action='mute_14d' AND created_at + INTERVAL '14 days' > NOW())
                               )
                           ),
                           kicked_at=(
                             SELECT MAX(applied_at) FROM oaaketh_offenses
                             WHERE chat_id=$1 AND telegram_id=$2
                               AND action='kick' AND applied_at IS NOT NULL
                           ),
                           updated_at=NOW()
                       WHERE chat_id=$1 AND telegram_id=$2""",
                    chat_id, telegram_id,
                )
                for row in offenses:
                    await conn.execute(
                        """INSERT INTO oaaketh_sanction_repairs(repair_key,session_id,details)
                           VALUES($1,$2,$3::jsonb)
                           ON CONFLICT(repair_key) DO NOTHING""",
                        f"false-self-link-offense:{int(row['id'])}",
                        int(row["session_id"]),
                        json.dumps({
                            "chat_id": chat_id,
                            "telegram_id": telegram_id,
                            "username": str(row["x_username"] or ""),
                            "offense_number": int(row["offense_number"]),
                            "action": str(row["action"]),
                            "own_link_verification_rows_removed": int(removed_own_rows or 0),
                        }),
                    )
        repaired += len(false_ids)
        logger.info(
            "[OAAKETH] Removed %s false self-link offense(s) for member %s in chat %s; lifted_active_mute=%s",
            len(false_ids), telegram_id, chat_id,
            bool(false_mute_is_active and not other_active_mute),
        )

    return repaired


PROFILE_RE = re.compile(r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,15})/?$", re.I)

def parse_profile_url(value: str) -> str | None:
    match = PROFILE_RE.fullmatch(str(value or "").strip().rstrip("/"))
    return match.group(1).lower() if match else None

async def link_identity(conn, chat_id: int, telegram_id: int, x_username: str,
                        telegram_username: str | None, display_name: str) -> str:
    clean = normalize_x_username(x_username)
    await conn.execute("SELECT pg_advisory_xact_lock($1)", int(telegram_id))
    linked = await conn.fetchrow(
        "SELECT x_username FROM oaaketh_x_identities WHERE telegram_id=$1 FOR UPDATE",
        int(telegram_id),
    )
    if linked and str(linked["x_username"]).lower() != clean:
        raise ValueError(f"Your Telegram account is already linked to @{linked['x_username']}.")
    await conn.execute(
        """INSERT INTO oaaketh_x_identities(x_username,telegram_id)
           VALUES($1,$2) ON CONFLICT(x_username) DO NOTHING""",
        clean, int(telegram_id),
    )
    owner = await conn.fetchval(
        "SELECT telegram_id FROM oaaketh_x_identities WHERE x_username=$1 FOR UPDATE",
        clean,
    )
    if int(owner) != int(telegram_id):
        raise ValueError(f"@{clean} is already linked to another Telegram account.")
    await conn.execute(
        """INSERT INTO oaaketh_members
             (chat_id,telegram_id,telegram_username,display_name,x_username)
           VALUES($1,$2,$3,$4,$5)
           ON CONFLICT(chat_id,telegram_id) DO UPDATE SET
             telegram_username=EXCLUDED.telegram_username,
             display_name=EXCLUDED.display_name,
             x_username=EXCLUDED.x_username,updated_at=NOW()""",
        int(chat_id), int(telegram_id), telegram_username,
        str(display_name or "")[:200], clean,
    )
    return clean

async def add_link_action(chat_id: int, topic_id: int, kind: str, telegram_id: int,
                          username: str | None, url: str, display_name: str = "",
                          *, privileged: bool = False) -> tuple[int, int]:
    if kind not in {"like","repost"}:
        raise ValueError("Unsupported engagement action.")
    parsed = parse_tweet_url(url)
    if not parsed or not parsed.username:
        raise ValueError("Use an X post URL containing its author's username (x.com/username/status/ID).")
    clean = parsed.username.lower()
    async with pool().acquire() as conn:
        async with conn.transaction():
            # Owners and bot admins can submit any author's post without claiming
            # that X identity or being subject to member progress/duplicate rules.
            if not privileged:
                await link_identity(conn, chat_id, telegram_id, clean, username, display_name)
                await conn.fetchval(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"{int(chat_id)}:{kind}:{parsed.url}",
                )
                duplicate = await conn.fetchval(
                    """SELECT EXISTS(
                         SELECT 1 FROM oaaketh_action_links
                         WHERE chat_id=$1 AND kind=$2 AND url=$3
                       )""",
                    int(chat_id), kind, parsed.url,
                )
                if duplicate:
                    raise ValueError("That post has already been submitted in this topic.")
                required = 20 if kind == "like" else 15
                available_other_links = await conn.fetchval(
                    """SELECT COUNT(*) FROM oaaketh_action_links
                       WHERE chat_id=$1 AND kind=$2 AND status='open'
                         AND owner_telegram_id<>$3""",
                    int(chat_id), kind, int(telegram_id),
                )
                # New groups need a seeding phase: allow members to publish links until
                # this member has enough OTHER open links available to complete.
                if _should_enforce_action_submission_gate(available_other_links, required):
                    completed = await conn.fetchval(
                        """SELECT COUNT(*) FROM oaaketh_action_completions c
                           JOIN oaaketh_action_links a ON a.id=c.action_id
                           WHERE c.telegram_id=$1 AND a.kind=$2 AND a.chat_id=$3
                             AND a.owner_telegram_id<>$1""",
                        int(telegram_id), kind, int(chat_id),
                    )
                    if int(completed or 0) < required:
                        raise ValueError(
                            f"Complete {required} other {kind} links first. "
                            f"Your progress is {int(completed or 0)}/{required}."
                        )
            row = await conn.fetchrow(
                """INSERT INTO oaaketh_action_links
                     (chat_id,topic_id,kind,owner_telegram_id,x_username,url,tweet_id)
                   VALUES($1,$2,$3,$4,$5,$6,$7)
                   RETURNING id""",
                int(chat_id), int(topic_id), kind, int(telegram_id), clean,
                parsed.url, parsed.tweet_id,
            )
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM oaaketh_action_links WHERE chat_id=$1 AND kind=$2 AND status='open'",
                int(chat_id), kind,
            )
            return int(row["id"]), int(count or 0)

async def add_follow_profile(chat_id: int, topic_id: int, telegram_id: int,
                             username: str | None, display_name: str, url: str,
                             *, privileged: bool = False) -> int:
    x_username = parse_profile_url(url)
    if not x_username:
        raise ValueError("Send a valid X profile link, for example https://x.com/username.")
    async with pool().acquire() as conn:
        async with conn.transaction():
            if not privileged:
                await link_identity(conn, chat_id, telegram_id, x_username, username, display_name)
                profile_url = f"https://x.com/{x_username}"
                await conn.fetchval(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"{int(chat_id)}:follow:{profile_url}",
                )
                duplicate = await conn.fetchval(
                    """SELECT EXISTS(
                         SELECT 1 FROM oaaketh_action_links
                         WHERE chat_id=$1 AND kind='follow' AND url=$2
                       )""",
                    int(chat_id), profile_url,
                )
                if duplicate:
                    raise ValueError("Your X profile is already listed in this Follow topic.")
            row = await conn.fetchrow(
                """INSERT INTO oaaketh_action_links
                     (chat_id,topic_id,kind,owner_telegram_id,x_username,url)
                   VALUES($1,$2,'follow',$3,$4,$5) RETURNING id""",
                int(chat_id), int(topic_id), int(telegram_id), x_username,
                f"https://x.com/{x_username}",
            )
            return int(row["id"])

async def mark_action_done(action_id: int, telegram_id: int, chat_id: int) -> tuple[bool, int]:
    async with pool().acquire() as conn:
        async with conn.transaction():
            action = await conn.fetchrow(
                "SELECT * FROM oaaketh_action_links WHERE id=$1 AND chat_id=$2 AND status='open' FOR UPDATE",
                int(action_id), int(chat_id),
            )
            if not action:
                raise ValueError("This engagement link is no longer active.")
            if int(action["owner_telegram_id"]) == int(telegram_id):
                raise ValueError("You cannot complete your own link.")
            inserted = await conn.fetchval(
                """INSERT INTO oaaketh_action_completions(action_id,telegram_id)
                   VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING action_id""",
                int(action_id), int(telegram_id),
            )
            count = await conn.fetchval(
                """SELECT COUNT(*) FROM oaaketh_action_completions
                   WHERE action_id=$1""",
                int(action_id),
            )
            return (
                inserted is not None,
                int(count or 0),
                str(action["kind"]),
                str(action["url"]),
            )


async def create_scheduled_session(chat_id: int, schedule_key: str,
                                  starts_at: datetime, submission_closes_at: datetime,
                                  ends_at: datetime) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    async with pool().acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT id,submission_open,submission_closes_at,status,submission_links_exported_at,submission_closed_notice_sent_at,daily_topic_open_notice_sent_at,done_prompt_message_id FROM oaaketh_sessions WHERE chat_id=$1 AND schedule_key=$2",
                int(chat_id), str(schedule_key),
            )
            if existing:
                return dict(existing)
            active = await conn.fetchval(
                "SELECT id FROM oaaketh_sessions WHERE chat_id=$1 AND status IN ('open','verifying')",
                int(chat_id),
            )
            if active:
                return {"id": int(active), "submission_open": False, "status": "open"}
            is_opening = starts_at <= now < submission_closes_at
            row = await conn.fetchrow(
                """INSERT INTO oaaketh_sessions
                     (chat_id,started_by,started_at,submission_open,
                      submission_closes_at,scheduled_end_at,schedule_key)
                   VALUES($1,0,$2,$3,$4,$5,$6)
                   ON CONFLICT(chat_id,schedule_key) WHERE schedule_key IS NOT NULL
                   DO NOTHING RETURNING id,submission_open,status""",
                int(chat_id), starts_at, is_opening, submission_closes_at,
                ends_at, str(schedule_key),
            )
            if row:
                return dict(row)
            row = await conn.fetchrow(
                "SELECT id,submission_open,submission_closes_at,status,submission_links_exported_at,submission_closed_notice_sent_at,daily_topic_open_notice_sent_at,done_prompt_message_id FROM oaaketh_sessions WHERE chat_id=$1 AND schedule_key=$2",
                int(chat_id), str(schedule_key),
            )
            return dict(row) if row else {}

async def recover_scheduled_submission_window(
    session_id: int, schedule_key: str, now: datetime,
) -> datetime | None:
    """Restore a full five-minute window if this scheduled opening was never announced."""
    row = await pool().fetchrow(
        """UPDATE oaaketh_sessions
           SET submission_open=TRUE,
               submission_closes_at=$3+INTERVAL '5 minutes'
           WHERE id=$1 AND schedule_key=$2 AND status='open'
             AND daily_topic_open_notice_sent_at IS NULL
             AND (submission_open=FALSE OR submission_closes_at <= $3)
           RETURNING submission_closes_at""",
        int(session_id), str(schedule_key), now,
    )
    return row["submission_closes_at"] if row else None


async def record_session_done(session_id: int, chat_id: int, telegram_id: int) -> tuple[bool, int]:
    """Record one DONE confirmation per participant and return the session total."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """INSERT INTO oaaketh_session_done_confirmations(session_id,chat_id,telegram_id)
                   SELECT $1,$2,$3
                   WHERE EXISTS (
                       SELECT 1 FROM oaaketh_submissions
                       WHERE session_id=$1 AND chat_id=$2 AND telegram_id=$3
                   )
                   ON CONFLICT(session_id,telegram_id) DO NOTHING
                   RETURNING telegram_id""",
                int(session_id), int(chat_id), int(telegram_id),
            )
            if inserted is None:
                participant = await conn.fetchval(
                    """SELECT EXISTS(
                         SELECT 1 FROM oaaketh_submissions
                         WHERE session_id=$1 AND chat_id=$2 AND telegram_id=$3
                       )""",
                    int(session_id), int(chat_id), int(telegram_id),
                )
                if not participant:
                    raise ValueError("You haven't entered the S1 session. Please wait for the next session.")
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM oaaketh_session_done_confirmations WHERE session_id=$1",
                int(session_id),
            )
            return inserted is not None, int(count or 0)


async def close_submission_window(session_id: int) -> bool:
    result = await pool().execute(
        """UPDATE oaaketh_sessions SET submission_open=FALSE
           WHERE id=$1 AND submission_open=TRUE""",
        int(session_id),
    )
    return str(result).endswith("1")

async def scheduled_sessions_due(now: datetime) -> list[dict[str, Any]]:
    rows = await pool().fetch(
        """SELECT id,chat_id,scheduled_end_at,status,schedule_key
           FROM oaaketh_sessions
           WHERE schedule_key IS NOT NULL AND status IN ('open','verification_failed','verifying')
             AND scheduled_end_at <= $1 AND verification_completed_at IS NULL
             AND (verification_retry_at IS NULL OR verification_retry_at <= $1)
             AND (verification_claimed_at IS NULL OR EXTRACT(EPOCH FROM ($1 - verification_claimed_at)) > 600)
           ORDER BY scheduled_end_at""",
        now,
    )
    return [dict(row) for row in rows]


async def claim_daily_topic_open(session_id: int, now: datetime) -> bool:
    claimed = await pool().fetchval(
        """UPDATE oaaketh_sessions SET daily_topic_open_claimed_at=$2
           WHERE id=$1 AND daily_topic_open_notice_sent_at IS NULL
             AND (daily_topic_open_claimed_at IS NULL
                  OR EXTRACT(EPOCH FROM ($2 - daily_topic_open_claimed_at)) > 600)
           RETURNING id""",
        int(session_id), now,
    )
    return claimed is not None


async def complete_daily_topic_open(session_id: int) -> None:
    await pool().execute(
        """UPDATE oaaketh_sessions SET daily_topic_open_notice_sent_at=NOW(),
             daily_topic_open_claimed_at=NULL WHERE id=$1""",
        int(session_id),
    )


async def release_daily_topic_open(session_id: int) -> None:
    await pool().execute(
        """UPDATE oaaketh_sessions SET daily_topic_open_claimed_at=NULL
           WHERE id=$1 AND daily_topic_open_notice_sent_at IS NULL""",
        int(session_id),
    )


async def claim_scheduled_verification(session_id: int, now: datetime) -> bool:
    claimed = await pool().fetchval(
        """UPDATE oaaketh_sessions SET verification_claimed_at=$2
           WHERE id=$1 AND verification_completed_at IS NULL
             AND (verification_retry_at IS NULL OR verification_retry_at <= $2)
             AND (verification_claimed_at IS NULL OR EXTRACT(EPOCH FROM ($2 - verification_claimed_at)) > 600)
           RETURNING id""",
        int(session_id), now,
    )
    return claimed is not None


async def release_scheduled_verification(session_id: int, retry_at: datetime | None = None) -> None:
    await pool().execute(
        """UPDATE oaaketh_sessions SET verification_claimed_at=NULL,
             verification_retry_at=$2 WHERE id=$1 AND verification_completed_at IS NULL""",
        int(session_id), retry_at,
    )


async def complete_scheduled_verification(session_id: int) -> None:
    await pool().execute(
        """UPDATE oaaketh_sessions SET verification_completed_at=NOW(),
             verification_claimed_at=NULL,verification_retry_at=NULL WHERE id=$1""",
        int(session_id),
    )


async def remove_action_link(action_id: int) -> None:
    await pool().execute("DELETE FROM oaaketh_action_links WHERE id=$1", int(action_id))


async def sync_configured_group(chat_id: int, title: str) -> None:
    await pool().execute(
        """INSERT INTO oaaketh_groups(chat_id,title,registered_by,enabled)
           VALUES($1,$2,0,TRUE)
           ON CONFLICT(chat_id) DO UPDATE SET title=EXCLUDED.title,enabled=TRUE,updated_at=NOW()""",
        int(chat_id), str(title or "")[:255],
    )



async def apply_pending_offenses(bot, limit: int = 100) -> int:
    rows = await pool().fetch(
        """SELECT id,chat_id,telegram_id,offense_number,created_at
           FROM oaaketh_offenses WHERE applied_at IS NULL
           ORDER BY created_at LIMIT $1""",
        max(1, min(int(limit), 500)),
    )
    applied = 0
    for row in rows:
        offense = int(row["offense_number"])
        chat_id = int(row["chat_id"])
        telegram_id = int(row["telegram_id"])
        try:
            if offense in {1, 2}:
                days = 7 if offense == 1 else 14
                until = row["created_at"] + timedelta(days=days)
                if until > datetime.now(timezone.utc):
                    await bot.restrict_chat_member(
                        chat_id=chat_id, user_id=telegram_id,
                        permissions=ChatPermissions(
                            can_send_messages=False, can_send_audios=False,
                            can_send_documents=False, can_send_photos=False,
                            can_send_videos=False, can_send_video_notes=False,
                            can_send_voice_notes=False, can_send_polls=False,
                            can_send_other_messages=False,
                            can_add_web_page_previews=False,
                        ),
                        until_date=until,
                    )
                    await pool().execute(
                        """UPDATE oaaketh_members SET muted_until=$3,updated_at=NOW()
                           WHERE chat_id=$1 AND telegram_id=$2""",
                        chat_id, telegram_id, until,
                    )
            else:
                until = row["created_at"] + timedelta(days=30)
                if until > datetime.now(timezone.utc):
                    await bot.restrict_chat_member(
                        chat_id=chat_id, user_id=telegram_id,
                        permissions=ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False, can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False),
                        until_date=until,
                    )
                    await pool().execute(
                        """UPDATE oaaketh_members SET muted_until=$3,updated_at=NOW()
                           WHERE chat_id=$1 AND telegram_id=$2""",
                        chat_id, telegram_id, until,
                    )
            await pool().execute(
                "UPDATE oaaketh_offenses SET applied_at=NOW() WHERE id=$1 AND applied_at IS NULL",
                int(row["id"]),
            )
            applied += 1
        except Exception:
            logger.exception("[OAAKETH] Pending offense %s could not be applied; it will retry", row["id"])
    return applied



async def get_oaaketh_admin_role(telegram_id: int) -> str | None:
    return await pool().fetchval(
        "SELECT role FROM oaaketh_admins WHERE telegram_id=$1", int(telegram_id)
    )


async def add_oaaketh_admin(telegram_id: int, actor_id: int) -> None:
    await pool().execute(
        """INSERT INTO oaaketh_admins(telegram_id,role,added_by)
           VALUES($1,'admin',$2)
           ON CONFLICT(telegram_id) DO UPDATE SET
             role=CASE WHEN oaaketh_admins.role='owner' THEN 'owner' ELSE 'admin' END,
             added_by=EXCLUDED.added_by""",
        int(telegram_id), int(actor_id),
    )
    await record_oaaketh_event("admin.added", "admin", telegram_id, actor_telegram_id=actor_id, payload={"role": "admin"})


async def remove_oaaketh_admin(telegram_id: int, actor_id: int) -> bool:
    role = await get_oaaketh_admin_role(telegram_id)
    if role != "admin":
        return False
    await pool().execute("DELETE FROM oaaketh_admins WHERE telegram_id=$1 AND role='admin'", int(telegram_id))
    await record_oaaketh_event("admin.removed", "admin", telegram_id, actor_telegram_id=actor_id, payload={"role": "admin"})
    return True


async def list_oaaketh_admins() -> list[Any]:
    return await pool().fetch(
        "SELECT telegram_id,role,added_by,created_at FROM oaaketh_admins ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END,created_at"
    )


async def record_oaaketh_event(
    event_type: str,
    entity_type: str,
    entity_id: str | int | None = None,
    actor_telegram_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Write an append-only audit event for an Oaaketh state transition."""
    await pool().execute(
        """INSERT INTO oaaketh_audit_log
           (event_type,entity_type,entity_id,actor_telegram_id,payload)
           VALUES($1,$2,$3,$4,$5::jsonb)""",
        str(event_type)[:100], str(entity_type)[:100],
        None if entity_id is None else str(entity_id),
        None if actor_telegram_id is None else int(actor_telegram_id),
        json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
    )


async def save_oaaketh_admin_pending(telegram_id: int, pending: dict[str, Any]) -> None:
    """Persist a super-admin input prompt so it survives process restarts."""
    value = dict(pending)
    if value.get("panel_key") is not None:
        value["panel_key"] = list(value["panel_key"])
    await pool().execute(
        """INSERT INTO oaaketh_admin_pending(telegram_id,pending_json)
           VALUES($1,$2::jsonb)
           ON CONFLICT(telegram_id) DO UPDATE
           SET pending_json=EXCLUDED.pending_json,updated_at=NOW()""",
        int(telegram_id),
        json.dumps(value, ensure_ascii=False, separators=(",", ":")),
    )


async def load_oaaketh_admin_pending(telegram_id: int) -> dict[str, Any] | None:
    row = await pool().fetchrow(
        "SELECT pending_json FROM oaaketh_admin_pending WHERE telegram_id=$1",
        int(telegram_id),
    )
    if not row:
        return None
    value = row["pending_json"]
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        return None
    if value.get("panel_key") is not None:
        value["panel_key"] = tuple(int(part) for part in value["panel_key"])
    return value


async def delete_oaaketh_admin_pending(telegram_id: int) -> None:
    await pool().execute(
        "DELETE FROM oaaketh_admin_pending WHERE telegram_id=$1",
        int(telegram_id),
    )


async def set_oaaketh_runtime_state(state_key: str, state: dict[str, Any]) -> None:
    await pool().execute(
        """INSERT INTO oaaketh_runtime_state(state_key,state_json)
           VALUES($1,$2::jsonb)
           ON CONFLICT(state_key) DO UPDATE
           SET state_json=EXCLUDED.state_json,updated_at=NOW()""",
        str(state_key)[:200],
        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
    )


async def get_oaaketh_runtime_state(state_key: str) -> dict[str, Any] | None:
    row = await pool().fetchrow(
        "SELECT state_json FROM oaaketh_runtime_state WHERE state_key=$1",
        str(state_key)[:200],
    )
    if not row:
        return None
    value = row["state_json"]
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else None

