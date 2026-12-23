from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timezone
from html import escape

from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .db import pool
from .blocked_users import BlockedUserCleanupBot

logger = logging.getLogger(__name__)
DEFAULT_DAILY_TIME = "12:00"
SEND_DELAY_SECONDS = 0.08


async def ensure_schema() -> None:
    await pool().execute(
        """
        CREATE TABLE IF NOT EXISTS referral_campaign_deliveries (
            id BIGSERIAL PRIMARY KEY,
            telegram_id BIGINT NOT NULL,
            delivery_type TEXT NOT NULL CHECK (delivery_type IN ('automatic','manual')),
            period_key DATE,
            status TEXT NOT NULL CHECK (status IN ('sent','failed')),
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at TIMESTAMPTZ
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_referral_campaign_auto_day
            ON referral_campaign_deliveries(telegram_id, period_key)
            WHERE delivery_type='automatic';
        CREATE INDEX IF NOT EXISTS ix_referral_campaign_delivery_created
            ON referral_campaign_deliveries(created_at DESC);
        INSERT INTO bot_settings(key,value) VALUES
            ('referral_campaign_auto_enabled','false'),
            ('referral_campaign_daily_time','12:00'),
            ('referral_campaign_milestone_count',''),
            ('referral_campaign_milestone_reward','')
        ON CONFLICT(key) DO NOTHING;
        """
    )


async def _get_setting(key: str, default: str = "") -> str:
    value = await pool().fetchval("SELECT value FROM bot_settings WHERE key=$1", key)
    return str(value) if value is not None else default


async def _set_setting(key: str, value: str) -> None:
    await pool().execute(
        """INSERT INTO bot_settings(key,value,updated_at) VALUES($1,$2,NOW())
           ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""",
        key, str(value),
    )


async def get_campaign_settings() -> dict[str, str | bool]:
    enabled = (await _get_setting("referral_campaign_auto_enabled", "false")).lower() == "true"
    daily_time = await _get_setting("referral_campaign_daily_time", DEFAULT_DAILY_TIME)
    milestone_count = await _get_setting("referral_campaign_milestone_count", "")
    milestone_reward = await _get_setting("referral_campaign_milestone_reward", "")
    return {
        "auto_enabled": enabled,
        "daily_time": daily_time,
        "milestone_count": milestone_count,
        "milestone_reward": milestone_reward,
    }


async def set_auto_enabled(enabled: bool) -> None:
    await _set_setting("referral_campaign_auto_enabled", "true" if enabled else "false")


async def set_daily_time(value: str) -> None:
    clean = str(value).strip()
    if clean.upper().endswith(" UTC"):
        clean = clean[:-4].strip()
    parsed = time.fromisoformat(clean)
    if parsed.second or parsed.microsecond:
        raise ValueError("Use HH:MM format.")
    await _set_setting("referral_campaign_daily_time", parsed.strftime("%H:%M"))


async def set_milestone_bonus(count: int, reward: str) -> None:
    if not 1 <= int(count) <= 100000:
        raise ValueError("Milestone count must be between 1 and 100,000.")
    clean_reward = str(reward).strip()
    if not clean_reward or len(clean_reward) > 100:
        raise ValueError("Enter a milestone reward of 1–100 characters.")
    await _set_setting("referral_campaign_milestone_count", str(int(count)))
    await _set_setting("referral_campaign_milestone_reward", clean_reward)


def build_referral_message(
    bot_username: str,
    telegram_id: int,
    role: str,
    milestone_count: str = "",
    milestone_reward: str = "",
) -> str:
    if role == "admin":
        reward_line = (
            "Earn <b>25%</b> of every successful credit purchase made by your referrals."
        )
    else:
        reward_line = (
            "Earn <b>50 credits</b> for every successful referral, plus "
            "<b>5%</b> of their successful credit purchases."
        )
    link = f"https://t.me/{bot_username.lstrip('@')}?start=ref_{int(telegram_id)}"
    lines = [
        "<b>Invite friends. Earn rewards with Noyra AI.</b>",
        "",
        reward_line,
        "",
        "Your friends receive <b>100 bonus credits</b> when they join using your referral link.",
    ]
    if milestone_count and milestone_reward:
        lines.extend([
            "",
            f"Invite <b>{escape(str(milestone_count))}</b> friends and unlock an extra <b>{escape(str(milestone_reward))}</b>.",
        ])
    lines.extend([
        "",
        "Your link:",
        f"<code>{escape(link)}</code>",
        "",
        "Share your link, grow your network and earn with Noyra AI.",
    ])
    return "\n".join(lines)


def referral_campaign_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Referrals", callback_data="referral:open"),
    ]])


async def get_campaign_stats() -> dict[str, int]:
    row = await pool().fetchrow(
        """SELECT
             COUNT(*) FILTER (WHERE delivery_type='automatic' AND status='sent') AS automatic_sent,
             COUNT(*) FILTER (WHERE delivery_type='manual' AND status='sent') AS manual_sent,
             COUNT(*) FILTER (WHERE status='failed') AS failed,
             COUNT(*) AS total
           FROM referral_campaign_deliveries"""
    )
    return {key: int(row[key] or 0) for key in ("automatic_sent", "manual_sent", "failed", "total")}


async def _send_to_user(bot, row, bot_username: str, *, delivery_type: str, period_key: date | None,
                        milestone_count: str, milestone_reward: str) -> str:
    telegram_id = int(row["telegram_id"])
    if delivery_type == "automatic":
        delivery_id = await pool().fetchval(
            """INSERT INTO referral_campaign_deliveries
                   (telegram_id,delivery_type,period_key,status)
               VALUES($1,'automatic',$2,'failed')
               ON CONFLICT (telegram_id,period_key) WHERE delivery_type='automatic'
               DO NOTHING RETURNING id""",
            telegram_id, period_key,
        )
        if delivery_id is None:
            return "skipped"
    else:
        delivery_id = await pool().fetchval(
            """INSERT INTO referral_campaign_deliveries
                   (telegram_id,delivery_type,status)
               VALUES($1,'manual','failed') RETURNING id""",
            telegram_id,
        )

    try:
        body = build_referral_message(
            bot_username, telegram_id, str(row["role"]),
            milestone_count, milestone_reward,
        )
        await bot.send_message(
            telegram_id,
            body,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=referral_campaign_keyboard(),
        )
        await pool().execute(
            "UPDATE referral_campaign_deliveries SET status='sent',sent_at=NOW(),error=NULL WHERE id=$1",
            delivery_id,
        )
        return "sent"
    except Exception as exc:
        await pool().execute(
            "UPDATE referral_campaign_deliveries SET status='failed',error=$2 WHERE id=$1",
            delivery_id, str(exc)[:1000],
        )
        logger.info("[REFERRAL CAMPAIGN] Delivery failed for %s", telegram_id, exc_info=True)
        return "failed"


async def _active_recipients(*, automatic_date: date | None = None):
    if automatic_date is None:
        return await pool().fetch(
            """SELECT telegram_id,role FROM user_accounts
               WHERE account_status='active' AND role IN ('user','admin')
               ORDER BY telegram_id"""
        )
    return await pool().fetch(
        """SELECT ua.telegram_id,ua.role FROM user_accounts ua
           WHERE ua.account_status='active' AND ua.role IN ('user','admin')
             AND NOT EXISTS (
                 SELECT 1 FROM referral_campaign_deliveries d
                 WHERE d.telegram_id=ua.telegram_id
                   AND d.delivery_type='automatic' AND d.period_key=$1
             )
           ORDER BY ua.telegram_id""",
        automatic_date,
    )


async def send_manual_campaign(bot) -> dict[str, int]:
    bot = BlockedUserCleanupBot(bot)
    me = await bot.get_me()
    settings = await get_campaign_settings()
    users = await _active_recipients()
    counts = {"sent": 0, "failed": 0, "skipped": 0, "total": len(users)}
    for row in users:
        result = await _send_to_user(
            bot, row, str(me.username or ""), delivery_type="manual", period_key=None,
            milestone_count=str(settings["milestone_count"]),
            milestone_reward=str(settings["milestone_reward"]),
        )
        counts[result] += 1
        await asyncio.sleep(SEND_DELAY_SECONDS)
    logger.info("[REFERRAL CAMPAIGN] Manual delivery finished: %s", counts)
    return counts


async def send_daily_campaign_if_due(bot, now: datetime | None = None) -> dict[str, int]:
    bot = BlockedUserCleanupBot(bot)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    settings = await get_campaign_settings()
    if not settings["auto_enabled"]:
        return {"sent": 0, "failed": 0, "skipped": 0, "total": 0}
    try:
        scheduled = time.fromisoformat(str(settings["daily_time"]))
    except ValueError:
        logger.error("[REFERRAL CAMPAIGN] Invalid daily delivery time: %s", settings["daily_time"])
        return {"sent": 0, "failed": 0, "skipped": 0, "total": 0}
    if now.time().replace(second=0, microsecond=0, tzinfo=None) < scheduled:
        return {"sent": 0, "failed": 0, "skipped": 0, "total": 0}

    me = await bot.get_me()
    today = now.date()
    users = await _active_recipients(automatic_date=today)
    counts = {"sent": 0, "failed": 0, "skipped": 0, "total": len(users)}
    for row in users:
        result = await _send_to_user(
            bot, row, str(me.username or ""), delivery_type="automatic", period_key=today,
            milestone_count=str(settings["milestone_count"]),
            milestone_reward=str(settings["milestone_reward"]),
        )
        counts[result] += 1
        await asyncio.sleep(SEND_DELAY_SECONDS)
    if counts["sent"] or counts["failed"]:
        logger.info("[REFERRAL CAMPAIGN] Daily delivery %s finished: %s", today, counts)
    return counts
