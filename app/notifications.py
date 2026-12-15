from __future__ import annotations

import asyncio
import logging
import json
import random
from datetime import datetime, timedelta, timezone

from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import repository
from .db import pool
from .blocked_users import BlockedUserCleanupBot
from .referral_campaigns import send_daily_campaign_if_due
from . import subscriptions
from .config import get_settings

logger = logging.getLogger(__name__)
POLL_SECONDS = 60
SEND_DELAY_SECONDS = 0.08
MODE_LABELS = {"basic": "Basic", "custom": "Custom", "plus": "Plus", "ultra": "Ultra"}


async def send_x_views_bonus_notice(bot, telegram_id: int, credits: int, days: int) -> None:
    """Send the standard X Views bonus notification for launch grants and admin regifts."""
    bot = BlockedUserCleanupBot(bot)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
        InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
    ]])
    await bot.send_message(
        int(telegram_id),
        f"🎉 Your {credits:,} 𝕏 Views Bonus Is Ready!\n\n"
        f"You’ve received {credits:,} bonus credits to buy {(credits * 1000) // 15:,} 𝕏 Views.\n\n"
        f"Use your bonus within {days} days before it expires.",
        reply_markup=keyboard,
    )


async def send_generation_resumed_broadcast(bot) -> dict[str, int]:
    """Notify every active Noyra account once for the latest generation-resume event."""
    bot = BlockedUserCleanupBot(bot)
    period_key = await repository.get_bot_setting("provider_generation_resumed_at", "")
    if not period_key:
        logger.warning("[NOTIFICATIONS] Resume broadcast skipped: no resume event timestamp")
        return {"sent": 0, "failed": 0, "skipped": 0}

    users = await pool().fetch(
        """SELECT telegram_id FROM user_accounts
           WHERE account_status='active' ORDER BY telegram_id"""
    )
    sent = failed = skipped = 0
    message = (
        "Noyra AI reply generation has resumed.\n\n"
        "You can now generate replies again.\n\n"
        "Thank you for your patience."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Persona", callback_data="user_persona:open"),
    ]])
    for row in users:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'provider_resumed',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, period_key,
        )
        if claimed is None:
            skipped += 1
            continue
        try:
            await bot.send_message(telegram_id, message, reply_markup=keyboard)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='provider_resumed' AND period_key=$2""",
                telegram_id, period_key,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Reply-generation resume notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='provider_resumed' AND period_key=$2""",
                telegram_id, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)

    logger.info(
        "[NOTIFICATIONS] Reply-generation resume broadcast finished sent=%s failed=%s skipped=%s",
        sent, failed, skipped,
    )
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def send_maintenance_broadcast(bot, *, enabled: bool) -> dict[str, int]:
    """Notify all active accounts once for a maintenance-mode transition."""
    bot = BlockedUserCleanupBot(bot)
    setting_key = "maintenance_mode_enabled_at" if enabled else "maintenance_mode_disabled_at"
    period_key = await repository.get_bot_setting(setting_key, "")
    if not period_key:
        logger.warning("[NOTIFICATIONS] Maintenance broadcast skipped: no transition timestamp")
        return {"sent": 0, "failed": 0, "skipped": 0}

    notification_type = "maintenance_on" if enabled else "maintenance_off"
    users = await pool().fetch(
        """SELECT telegram_id FROM user_accounts
           WHERE account_status='active' ORDER BY telegram_id"""
    )
    if enabled:
        message = (
            "Noyra AI is temporarily under maintenance.\n\n"
            "Reply generation is paused while we carry out maintenance. "
            "Your dashboard and persona remain available."
        )
    else:
        message = (
            "Noyra AI reply generation has resumed.\n\n"
            "You can now generate replies again.\n\n"
            "Thank you for your patience."
        )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Persona", callback_data="user_persona:open"),
    ]])
    sent = failed = skipped = 0
    for row in users:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, notification_type, period_key,
        )
        if claimed is None:
            skipped += 1
            continue
        try:
            await bot.send_message(telegram_id, message, reply_markup=keyboard)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3""",
                telegram_id, notification_type, period_key,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Maintenance notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3""",
                telegram_id, notification_type, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)
    logger.info("[NOTIFICATIONS] Maintenance broadcast finished enabled=%s sent=%s failed=%s skipped=%s", enabled, sent, failed, skipped)
    return {"sent": sent, "failed": failed, "skipped": skipped}


def _keyboard(*, second_label: str, second_callback: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text=second_label, callback_data=second_callback),
    ]])


def _day_bounds(day):
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


async def _notification_users():
    return await pool().fetch(
        """SELECT ua.telegram_id, ua.role, ua.created_at,
                  COALESCE(cp.reply_mode, CASE WHEN ua.role IN ('admin','super_admin') THEN 'plus' ELSE 'basic' END) AS reply_mode,
                  COALESCE(tp.display_name,'there') AS display_name,
                  tp.last_active_at,
                  (SELECT MAX(dr.created_at) FROM delivered_replies dr
                   WHERE dr.telegram_id=ua.telegram_id) AS last_reply_at
           FROM user_accounts ua
           LEFT JOIN creator_profiles cp ON cp.telegram_id=ua.telegram_id
           LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
           WHERE ua.account_status='active'
           ORDER BY ua.created_at""",
    )


async def _schedule_one(telegram_id: int, kind: str, period_key: str, scheduled_at: datetime) -> None:
    if kind == "views_total_recap":
        # The launch recap must be promoted to "now" if an earlier rollout
        # already created the same launch key with a randomized future time.
        await pool().execute(
            """INSERT INTO notification_schedules(telegram_id,notification_type,period_key,scheduled_at)
               VALUES($1,$2,$3,$4)
               ON CONFLICT(telegram_id,notification_type,period_key) DO UPDATE
               SET scheduled_at=LEAST(notification_schedules.scheduled_at,EXCLUDED.scheduled_at)
               WHERE notification_schedules.sent_at IS NULL""",
            int(telegram_id), kind, period_key, scheduled_at,
        )
        return
    await pool().execute(
        """INSERT INTO notification_schedules(telegram_id,notification_type,period_key,scheduled_at)
           VALUES($1,$2,$3,$4) ON CONFLICT(telegram_id,notification_type,period_key) DO NOTHING""",
        int(telegram_id), kind, period_key, scheduled_at,
    )


async def _prepare_schedules(now: datetime) -> None:
    users = await _notification_users()
    day_start, day_end = _day_bounds(now.date())
    day_key = now.date().isoformat()
    for user in users:
        telegram_id = int(user["telegram_id"])
        # Views notifications are independent of Replies Recap.
        # Skip users who have never placed an X Views order.
        has_views_orders = await pool().fetchval(
            "SELECT EXISTS(SELECT 1 FROM x_views_orders WHERE telegram_id=$1)",
            telegram_id,
        )
        if has_views_orders:
            # Lifetime total recap: send immediately on first activation, then every 7 days.
            last_total_views_sent = await pool().fetchval(
                """SELECT MAX(sent_at) FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='views_total_recap'
                     AND sent_at IS NOT NULL""",
                telegram_id,
            )
            next_total_due = (
                now if last_total_views_sent is None
                else last_total_views_sent + timedelta(days=7)
            )
            if now >= next_total_due:
                weekly_key = (
                    "launch_views_total_v1" if last_total_views_sent is None
                    else "weekly:" + next_total_due.strftime("%Y%m%dT%H%M%S")
                )
                await _schedule_one(
                    telegram_id, "views_total_recap", weekly_key, next_total_due,
                )

            # Daily Views recap runs independently, at a random time each UTC day.
            await _schedule_one(
                telegram_id, "views_daily_recap", day_key,
                day_start + timedelta(seconds=random.randint(0, 86399)),
            )
        # Daily recap starts only after the account has been active for 24 hours.
        if user["created_at"] and user["created_at"] <= now - timedelta(hours=24):
            await _schedule_one(
                telegram_id, "daily_recap", day_key,
                day_start + timedelta(seconds=random.randint(0, 86399)),
            )
        # Mode discovery: at most two randomized opportunities per day.
        first_slot = random.randint(0, 17 * 3600)
        second_slot = min(86399, first_slot + random.randint(3 * 3600, 6 * 3600))
        await _schedule_one(
            telegram_id, "mode_discovery", day_key + ":1",
            day_start + timedelta(seconds=first_slot),
        )
        await _schedule_one(
            telegram_id, "mode_discovery", day_key + ":2",
            day_start + timedelta(seconds=second_slot),
        )
        # Comeback nudge is tied to the last successful reply, so it only repeats
        # after the user generates replies again and starts a new inactive period.
        last_reply = user["last_reply_at"] or user["created_at"]
        if last_reply and last_reply.tzinfo is None:
            last_reply = last_reply.replace(tzinfo=timezone.utc)
        if last_reply and last_reply <= now - timedelta(days=3):
            inactive_key = last_reply.astimezone(timezone.utc).isoformat()
            # A fresh successful reply cancels any older, not-yet-sent nudge.
            await pool().execute(
                """DELETE FROM notification_schedules
                   WHERE telegram_id=$1 AND notification_type='comeback'
                     AND sent_at IS NULL AND period_key<>$2""",
                telegram_id, inactive_key,
            )
            await _schedule_one(
                telegram_id, "comeback", inactive_key,
                now + timedelta(seconds=random.randint(0, 6 * 3600)),
            )
        else:
            await pool().execute(
                """DELETE FROM notification_schedules
                   WHERE telegram_id=$1 AND notification_type='comeback' AND sent_at IS NULL""",
                telegram_id,
            )


async def _daily_recap_data(telegram_id: int, day):
    start, end = _day_bounds(day)
    row = await pool().fetchrow(
        """SELECT
             (SELECT COUNT(*) FROM delivered_replies
              WHERE telegram_id=$1 AND created_at >= $2 AND created_at < $3) AS replies,
             (SELECT COALESCE(SUM(-amount),0) FROM credit_ledger
              WHERE telegram_id=$1 AND entry_type='debit' AND created_at >= $2 AND created_at < $3) AS credits_spent,
             (SELECT mode FROM provider_usage_events
              WHERE telegram_id=$1 AND request_type='generation'
                AND created_at >= $2 AND created_at < $3
              ORDER BY created_at DESC LIMIT 1) AS used_mode""",
        int(telegram_id), start, end,
    )
    current_mode = await repository.get_creator_reply_mode(telegram_id)
    mode = str(row["used_mode"] or current_mode or "basic").lower()
    return int(row["replies"] or 0), int(row["credits_spent"] or 0), MODE_LABELS.get(mode, mode.title())


async def _send_daily_recap(bot, telegram_id: int, *, day) -> None:
    replies, spent, mode = await _daily_recap_data(telegram_id, day)
    yesterday = day.strftime("%d %b %Y")
    text = (
        f"Your Noyra daily recap · <b>{yesterday}</b>\n\n"
        f"Replies generated: <b>{replies:,}</b>\n"
        f"Credits spent: <b>{spent:,}</b>\n"
        f"Reply Mode: <b>{mode}</b>\n\n"
        "Use the buttons below to explore your Noyra setup."
    )
    await bot.send_message(
        telegram_id, text, parse_mode=ParseMode.HTML,
        reply_markup=_keyboard(second_label="Reply Mode", second_callback="reply_mode:open"),
    )


async def _views_recap_data(telegram_id: int, *, day=None) -> tuple[int, int]:
    if day is None:
        row = await pool().fetchrow(
            """SELECT COUNT(*) AS orders, COALESCE(SUM(quantity),0) AS views
               FROM x_views_orders WHERE telegram_id=$1""",
            int(telegram_id),
        )
    else:
        start, end = _day_bounds(day)
        row = await pool().fetchrow(
            """SELECT COUNT(*) AS orders, COALESCE(SUM(quantity),0) AS views
               FROM x_views_orders
               WHERE telegram_id=$1 AND created_at >= $2 AND created_at < $3""",
            int(telegram_id), start, end,
        )
    return int(row["orders"] or 0), int(row["views"] or 0)


def _views_recap_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
    ]])


async def _send_total_views_recap(bot, telegram_id: int) -> None:
    orders, views = await _views_recap_data(telegram_id)
    message = (
        "<b>𝕏 Views — Total Recap</b>\n\n"
        "Here's your total X Views order summary since you started using Noyra AI.\n\n"
        f"Total Orders: <b>{orders:,}</b>\n"
        f"Total Views Ordered: <b>{views:,}</b>\n\n"
        "Keep growing your reach with X Views."
    )
    await bot.send_message(
        telegram_id, message, parse_mode=ParseMode.HTML,
        reply_markup=_views_recap_keyboard(),
    )


async def _send_daily_views_recap_code_fix(bot) -> dict[str, int]:
    """Resend the 14 Dec 2026 daily Views recap in one copy-friendly code block."""
    bot = BlockedUserCleanupBot(bot)
    recap_day = datetime(2026, 12, 14, tzinfo=timezone.utc).date()
    period_key = "2026-12-14"
    users = await pool().fetch(
        """SELECT ua.telegram_id FROM user_accounts ua
           WHERE ua.account_status='active'
             AND EXISTS (
                 SELECT 1 FROM x_views_orders o WHERE o.telegram_id=ua.telegram_id
             )
           ORDER BY ua.telegram_id"""
    )
    sent = failed = skipped = 0
    for row in users:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'views_daily_recap_code_fix',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, period_key,
        )
        if claimed is None:
            skipped += 1
            continue
        try:
            await _send_daily_views_recap(bot, telegram_id, day=recap_day)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='views_daily_recap_code_fix'
                     AND period_key=$2""",
                telegram_id, period_key,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[X_VIEWS_RECAP] Copy-format catch-up failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='views_daily_recap_code_fix'
                     AND period_key=$2""",
                telegram_id, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)
    if sent or failed:
        logger.info(
            "[X_VIEWS_RECAP] Copy-format catch-up date=%s sent=%s failed=%s skipped=%s",
            period_key, sent, failed, skipped,
        )
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def _send_daily_views_recap(bot, telegram_id: int, *, day) -> None:
    orders, views = await _views_recap_data(telegram_id, day=day)
    recap_date = day.strftime("%d %b %Y")
    message = (
        f"<code>𝕏 Views — Daily Recap · {recap_date}\\n\\n"
        "Here's your 𝕏 Views order activity for yesterday.\\n\\n"
        f"Orders Placed: {orders:,} • Views Ordered: {views:,}\\n\\n"
        "Thanks for using Noyra AI.</code>"
    )
    await bot.send_message(
        telegram_id, message, parse_mode=ParseMode.HTML,
        reply_markup=_views_recap_keyboard(),
    )

async def _send_comeback(bot, telegram_id: int, period_key: str) -> None:
    row = await pool().fetchrow(
        """SELECT COALESCE(MAX(dr.created_at), ua.created_at) AS last_reply
           FROM user_accounts ua
           LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
           WHERE ua.telegram_id=$1 GROUP BY ua.created_at""",
        int(telegram_id),
    )
    last_reply = row["last_reply"] if row else None
    if not last_reply:
        return
    if last_reply.tzinfo is None:
        last_reply = last_reply.replace(tzinfo=timezone.utc)
    days = max(3, (datetime.now(timezone.utc) - last_reply).days)
    balances = await repository.get_credit_balances(telegram_id)
    text = (
        "👋 <b>Your Noyra workspace is ready</b>\n\n"
        f"You haven't generated replies in <b>{days} days</b>.\n"
        f"<b>Credits available:</b> {balances['total']:,}\n"
        f"<b>Daily free credits:</b> {balances['daily']}/{balances['daily_limit']}\n\n"
        "Send an X post link or paste a list to get started."
    )
    await bot.send_message(
        telegram_id, text, parse_mode=ParseMode.HTML,
        reply_markup=_keyboard(second_label="My Persona", second_callback="user_persona:open"),
    )


async def _send_mode_discovery(
    bot,
    telegram_id: int,
    slot: int,
    *,
    enforce_usage_threshold: bool = True,
) -> bool:
    role = await pool().fetchval("SELECT role FROM user_accounts WHERE telegram_id=$1", int(telegram_id))
    mode = await repository.get_creator_reply_mode(telegram_id, str(role or "user"))
    # Automatic notifications are earned through genuine usage. Manual
    # Super Admin broadcasts bypass this threshold but still skip Ultra users.
    if enforce_usage_threshold:
        today_count = await repository.get_creator_daily_delivered_count(telegram_id)
        threshold = 5 if slot == 1 else 15
        if today_count < threshold:
            return False
    if mode == "basic":
        text = (
            "Want more natural, considered replies?\n\n"
            "Explore <b>Plus</b> for stronger quality checks, <b>Custom</b> for your own instructions, "
            "or <b>Ultra</b> for the most advanced reply workflow."
        )
    elif mode == "plus":
        text = (
            "Already using Plus? There's another level to explore.\n\n"
            "<b>Ultra</b> adds a more intensive refinement process for creators who want to push reply quality further."
        )
    elif mode == "custom":
        text = (
            "Your voice is already in your hands with Custom Mode.\n\n"
            "You can also explore <b>Plus</b> and <b>Ultra</b> for additional quality checks and refinement."
        )
    else:
        return False
    await bot.send_message(
        telegram_id, text, parse_mode=ParseMode.HTML,
        reply_markup=_keyboard(second_label="Reply Modes", second_callback="reply_mode:open"),
    )
    return True


async def send_daily_recap_broadcast(bot) -> dict[str, int]:
    """One-time Super Admin-triggered recap of the previous UTC day."""
    bot = BlockedUserCleanupBot(bot)
    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    users = await pool().fetch(
        """SELECT telegram_id FROM user_accounts
           WHERE account_status='active'
             AND created_at <= NOW()-INTERVAL '24 hours'
           ORDER BY telegram_id"""
    )
    sent = failed = skipped = 0
    campaign = "manual_daily_recap:" + today.isoformat()
    for row in users:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'daily_recap',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, campaign,
        )
        if claimed is None:
            skipped += 1
            continue
        try:
            await _send_daily_recap(bot, telegram_id, day=yesterday)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='daily_recap' AND period_key=$2""",
                telegram_id, campaign,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Daily recap failed for %s", telegram_id, exc_info=True)
        await asyncio.sleep(SEND_DELAY_SECONDS)
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def _deliver_due(bot, now: datetime) -> None:
    rows = await pool().fetch(
        """SELECT telegram_id,notification_type,period_key
           FROM notification_schedules
           WHERE sent_at IS NULL AND scheduled_at <= $1
             AND (
               notification_type NOT IN ('daily_recap','views_total_recap','views_daily_recap')
               OR EXISTS (
                   SELECT 1 FROM user_accounts u
                   WHERE u.telegram_id=notification_schedules.telegram_id
                     AND u.account_status='active'
                     AND (
                       notification_schedules.notification_type <> 'daily_recap'
                       OR u.created_at <= $1-INTERVAL '24 hours'
                     )
               )
             )
           ORDER BY scheduled_at LIMIT 200""",
        now,
    )
    for row in rows:
        telegram_id = int(row["telegram_id"])
        kind = str(row["notification_type"])
        period_key = str(row["period_key"])
        try:
            if kind == "daily_recap":
                claimed = await pool().fetchval(
                    """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
                       VALUES($1,'daily_recap',$2)
                       ON CONFLICT DO NOTHING RETURNING telegram_id""",
                    telegram_id, period_key,
                )
                if claimed is not None:
                    recap_day = datetime.fromisoformat(period_key).date() - timedelta(days=1)
                    await _send_daily_recap(bot, telegram_id, day=recap_day)
                    await pool().execute(
                        """UPDATE notification_deliveries SET sent_at=NOW()
                           WHERE telegram_id=$1 AND notification_type='daily_recap' AND period_key=$2""",
                        telegram_id, period_key,
                    )
            elif kind == "views_total_recap":
                claimed = await pool().fetchval(
                    """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
                       VALUES($1,'views_total_recap',$2)
                       ON CONFLICT DO NOTHING RETURNING telegram_id""",
                    telegram_id, period_key,
                )
                if claimed is not None:
                    await _send_total_views_recap(bot, telegram_id)
                    await pool().execute(
                        """UPDATE notification_deliveries SET sent_at=NOW()
                           WHERE telegram_id=$1 AND notification_type='views_total_recap' AND period_key=$2""",
                        telegram_id, period_key,
                    )
            elif kind == "views_daily_recap":
                claimed = await pool().fetchval(
                    """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
                       VALUES($1,'views_daily_recap',$2)
                       ON CONFLICT DO NOTHING RETURNING telegram_id""",
                    telegram_id, period_key,
                )
                if claimed is not None:
                    recap_day = datetime.fromisoformat(period_key).date() - timedelta(days=1)
                    await _send_daily_views_recap(bot, telegram_id, day=recap_day)
                    await pool().execute(
                        """UPDATE notification_deliveries SET sent_at=NOW()
                           WHERE telegram_id=$1 AND notification_type='views_daily_recap' AND period_key=$2""",
                        telegram_id, period_key,
                    )
            elif kind == "comeback":
                await _send_comeback(bot, telegram_id, period_key)
            elif kind == "mode_discovery":
                slot = int(period_key.rsplit(":", 1)[-1])
                sent = await _send_mode_discovery(bot, telegram_id, slot)
                if not sent:
                    # Mark an unearned slot as consumed; the second slot remains.
                    pass
            await pool().execute(
                """UPDATE notification_schedules SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3 AND sent_at IS NULL""",
                telegram_id, kind, period_key,
            )
        except Exception:
            logger.info("[NOTIFICATIONS] %s failed for %s", kind, telegram_id, exc_info=True)
            if kind in {"views_total_recap", "views_daily_recap"}:
                # Release the idempotency claim and retry later; never silently lose a recap.
                await pool().execute(
                    """DELETE FROM notification_deliveries
                       WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3 AND sent_at IS NULL""",
                    telegram_id, kind, period_key,
                )
                await pool().execute(
                    """UPDATE notification_schedules SET scheduled_at=$4
                       WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3 AND sent_at IS NULL""",
                    telegram_id, kind, period_key, now + timedelta(minutes=15),
                )
            else:
                # Preserve the existing handling for other notification types.
                await pool().execute(
                    """UPDATE notification_schedules SET sent_at=NOW()
                       WHERE telegram_id=$1 AND notification_type=$2 AND period_key=$3 AND sent_at IS NULL""",
                    telegram_id, kind, period_key,
                )
        await asyncio.sleep(SEND_DELAY_SECONDS)


CREDIT_BONUS_CAMPAIGN_START = datetime(2026, 12, 5, tzinfo=timezone.utc)
CREDIT_BONUS_CAMPAIGN_END = datetime(2026, 12, 11, tzinfo=timezone.utc)


def _credit_bonus_campaign_message(now: datetime) -> str:
    remaining_seconds = max(0, int((CREDIT_BONUS_CAMPAIGN_END - now).total_seconds()))
    days_left = max(1, min(7, (remaining_seconds + 86399) // 86400))
    return (
        "🎉 <b>7-Day Credit Bonus</b>\n\n"
        f"Days: {days_left} days left.\n\n"
        "Purchase credits this week and receive an extra <b>25% bonus</b>!\n"
        "Bonus applies to purchased credits only."
    )


def _credit_bonus_campaign_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Purchase Credit", callback_data="credits:amounts"),
        InlineKeyboardButton(style="success", text="Subscribe", callback_data="subscribe:open"),
    ]])


async def send_credit_bonus_campaign_broadcast(bot, *, period_key: str) -> dict[str, int]:
    bot = BlockedUserCleanupBot(bot)
    users = await pool().fetch(
        "SELECT telegram_id FROM user_accounts WHERE account_status='active' ORDER BY telegram_id"
    )
    sent = failed = skipped = 0
    message = _credit_bonus_campaign_message(datetime.now(timezone.utc))
    keyboard = _credit_bonus_campaign_keyboard()
    for row in users:
        uid = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'credit_bonus_7d',$2) ON CONFLICT DO NOTHING RETURNING telegram_id""",
            uid, period_key,
        )
        if claimed is None:
            skipped += 1
            continue
        try:
            await bot.send_message(uid, message, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='credit_bonus_7d' AND period_key=$2""",
                uid, period_key,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Credit bonus campaign message failed for %s", uid, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='credit_bonus_7d' AND period_key=$2""",
                uid, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)
    return {"sent":sent,"failed":failed,"skipped":skipped}


async def _run_credit_bonus_campaign(bot, now: datetime) -> None:
    if not (CREDIT_BONUS_CAMPAIGN_START <= now < CREDIT_BONUS_CAMPAIGN_END):
        return

    # Claim the launch globally, so multiple worker instances/restarts cannot
    # rebroadcast the announcement to everyone. Follow-up ads use one unique
    # 12-hour slot per user and are separately deduplicated in notification_deliveries.
    launch_claim = await pool().fetchval(
        """INSERT INTO bot_settings(key,value,updated_at)
           VALUES('credit_bonus_7d_launch_broadcast_done','true',NOW())
           ON CONFLICT(key) DO NOTHING RETURNING value"""
    )
    if launch_claim:
        await send_credit_bonus_campaign_broadcast(bot, period_key="credit_bonus_7d:launch")

    # Send the corrected message once after this code update is deployed.
    # A global claim prevents duplicate broadcasts across multiple workers.
    format_update_claim = await pool().fetchval(
        """INSERT INTO bot_settings(key,value,updated_at)
           VALUES('credit_bonus_7d_format_update_broadcast_done','true',NOW())
           ON CONFLICT(key) DO NOTHING RETURNING value"""
    )
    if format_update_claim:
        await send_credit_bonus_campaign_broadcast(
            bot, period_key="credit_bonus_7d:format_update"
        )

    elapsed_hours = int((now - CREDIT_BONUS_CAMPAIGN_START).total_seconds() // 3600)
    if elapsed_hours >= 12:
        slot = elapsed_hours // 12
        period_key = f"credit_bonus_7d:followup:{slot}"
        await send_credit_bonus_campaign_broadcast(bot, period_key=period_key)


async def _retroactive_credit_bonus_today() -> None:
    campaign_start = CREDIT_BONUS_CAMPAIGN_START
    today_end = campaign_start + timedelta(days=1)
    rows = await pool().fetch(
        """SELECT p.tx_hash,p.telegram_id,
                  COALESCE(NULLIF(p.credited_credits,0),pi.credits) AS purchased
           FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
           WHERE p.status='swept' AND COALESCE(pi.purpose,'credits')='credits'
             AND p.created_at >= $1 AND p.created_at < $2
           ORDER BY p.id""",
        campaign_start, today_end,
    )
    applied = 0
    for row in rows:
        purchased = max(0, int(row["purchased"] or 0))
        bonus = purchased * 25 // 100
        if bonus <= 0:
            continue
        uid = int(row["telegram_id"])
        ref = f"credit-bonus-7d:retro:{row['tx_hash']}"
        async with pool().acquire() as conn:
            async with conn.transaction():
                entry = await conn.fetchrow(
                    """INSERT INTO credit_ledger(
                         telegram_id,amount,entry_type,reference,description,metadata
                       ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                       ON CONFLICT(reference) DO NOTHING RETURNING id""",
                    uid, bonus, ref, f"Retroactive 7-day 25% purchase bonus ({purchased} purchased)",
                    json.dumps({"campaign":"credit_bonus_7d","percent":25,
                               "purchase_credits":purchased,"payment_tx_hash":str(row["tx_hash"]),
                               "retroactive":True}),
                )
                if entry:
                    await conn.execute(
                        """INSERT INTO credit_accounts(telegram_id,balance)
                           VALUES($1,$2) ON CONFLICT(telegram_id) DO UPDATE
                           SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()""",
                        uid, bonus,
                    )
                    applied += bonus
    logger.info("[NOTIFICATIONS] Retroactive credit bonus applied: %s credits", applied)


async def _send_missed_50_credit_regift_notices(bot, now: datetime) -> dict[str, int]:
    """Catch up recipients of earlier 50-credit admin regifts without awarding credits again."""
    rows = await pool().fetch(
        """SELECT g.telegram_id, g.campaign_id, g.bonus_credits, g.expires_at
           FROM x_views_bonus_grants g
           JOIN x_views_bonus_campaigns c ON c.campaign_id=g.campaign_id
           WHERE c.campaign_name='Super Admin X Views Regift'
             AND c.credits_per_user=50
             AND g.bonus_credits=50
             AND g.expires_at>$1
           ORDER BY g.awarded_at,g.telegram_id""",
        now,
    )
    sent = failed = skipped = 0
    for row in rows:
        telegram_id = int(row["telegram_id"])
        campaign_id = str(row["campaign_id"])
        period_key = f"regift_50_catchup:{campaign_id}"
        # Recover a worker interruption after a claim but before delivery.
        await pool().execute(
            """DELETE FROM notification_deliveries
               WHERE telegram_id=$1 AND notification_type='x_views_bonus_regift_catchup'
                 AND period_key=$2 AND sent_at IS NULL AND created_at<$3""",
            telegram_id, period_key, now - timedelta(minutes=10),
        )
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'x_views_bonus_regift_catchup',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, period_key,
        )
        if claimed is None:
            skipped += 1
            continue
        seconds_left = max(0, (row["expires_at"] - now).total_seconds())
        days_left = max(1, int((seconds_left + 86399) // 86400))
        try:
            await send_x_views_bonus_notice(bot, telegram_id, int(row["bonus_credits"]), days_left)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_regift_catchup'
                     AND period_key=$2""",
                telegram_id, period_key,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[X_VIEWS_BONUS] 50-credit regift catch-up notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_regift_catchup'
                     AND period_key=$2""",
                telegram_id, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)
    logger.info("[X_VIEWS_BONUS] 50-credit regift catch-up finished sent=%s failed=%s skipped=%s", sent, failed, skipped)
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def _run_x_views_bonus_campaign(bot, now: datetime) -> None:
    """Award every account once, deliver the launch note, and remind at 09:00/21:00 WAT."""
    await repository.award_x_views_bonus_to_all(
        extra_telegram_ids=list(get_settings().super_admin_ids)
    )
    await pool().execute(
        """UPDATE x_views_bonus_accounts
           SET remaining_credits=0,updated_at=NOW()
           WHERE expires_at <= $1 AND remaining_credits > 0""",
        now,
    )

    initial_period = "x_views_20_launch_20261207"
    # Recover a worker interruption that happened after claiming but before sending.
    await pool().execute(
        """DELETE FROM notification_deliveries
           WHERE notification_type='x_views_bonus_initial'
             AND sent_at IS NULL AND created_at < $1""",
        now - timedelta(minutes=10),
    )
    initial_users = await pool().fetch(
        """SELECT g.telegram_id
           FROM x_views_bonus_grants g
           JOIN user_accounts u ON u.telegram_id=g.telegram_id
           WHERE u.account_status='active' AND g.campaign_id='launch_20261207'
             AND g.remaining_credits>0 AND g.expires_at>$1
             AND NOT EXISTS (
                 SELECT 1 FROM notification_deliveries d
                 WHERE d.telegram_id=g.telegram_id
                   AND d.notification_type='x_views_bonus_initial'
                   AND d.period_key=$2 AND d.sent_at IS NOT NULL
             )
           ORDER BY g.awarded_at,g.telegram_id""",
        now, initial_period,
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
        InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
    ]])
    for row in initial_users:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'x_views_bonus_initial',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, initial_period,
        )
        if claimed is None:
            continue
        try:
            await send_x_views_bonus_notice(bot, telegram_id, 20, 14)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_initial' AND period_key=$2""",
                telegram_id, initial_period,
            )
        except Exception:
            logger.info("[X_VIEWS_BONUS] Initial notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_initial' AND period_key=$2""",
                telegram_id, initial_period,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)

    # Nigeria time (WAT, UTC+1): one reminder in the morning and one at night.
    local_now = now + timedelta(hours=1)
    if local_now.hour not in {9, 21} or local_now.minute > 5:
        return
    slot = "morning" if local_now.hour == 9 else "night"
    period_key = f"{local_now.date().isoformat()}:{slot}"
    await pool().execute(
        """DELETE FROM notification_deliveries
           WHERE notification_type='x_views_bonus_reminder'
             AND sent_at IS NULL AND created_at < $1""",
        now - timedelta(minutes=10),
    )
    bonus_settings = await repository.get_x_views_bonus_settings()
    if not bonus_settings["reminders"]:
        return
    reminders = await pool().fetch(
        """SELECT g.telegram_id,SUM(g.remaining_credits) AS remaining_credits,
                  MIN(g.expires_at) FILTER (WHERE g.remaining_credits>0) AS expires_at
           FROM x_views_bonus_grants g
           JOIN user_accounts u ON u.telegram_id=g.telegram_id
           WHERE u.account_status='active' AND g.remaining_credits>0 AND g.expires_at>$1
           GROUP BY g.telegram_id
           ORDER BY MIN(g.expires_at),g.telegram_id""",
        now,
    )
    for row in reminders:
        telegram_id = int(row["telegram_id"])
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'x_views_bonus_reminder',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, period_key,
        )
        if claimed is None:
            continue
        seconds_left = max(0, (row["expires_at"] - now).total_seconds())
        days_left = max(1, int((seconds_left + 86399) // 86400))
        reminder = (
            "Your 𝕏 Views Bonus Is Waiting!\n\n"
            f"You still have {int(row['remaining_credits']):,} bonus credits available for {(int(row['remaining_credits']) * 1000) // 15:,} 𝕏 Views.\n\n"
            f"Use your bonus before it expires in {days_left} day(s)."
        )
        try:
            await bot.send_message(telegram_id, reminder, reply_markup=keyboard)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_reminder' AND period_key=$2""",
                telegram_id, period_key,
            )
        except Exception:
            logger.info("[X_VIEWS_BONUS] Reminder failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_reminder' AND period_key=$2""",
                telegram_id, period_key,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)


async def _deliver_pending_admin_regift_notices(bot, now: datetime) -> None:
    """Durably deliver notifications for the most recently queued admin regift."""
    campaign_id = await repository.get_bot_setting("x_views_admin_regift_pending_campaign", "admin_regift_075e1bea3cd540bd90f693589bb9b674")
    if not campaign_id:
        return

    rows = await pool().fetch(
        """SELECT g.telegram_id,g.bonus_credits,g.expires_at
           FROM x_views_bonus_grants g
           JOIN x_views_bonus_campaigns c ON c.campaign_id=g.campaign_id
           WHERE g.campaign_id=$1
           ORDER BY g.telegram_id""",
        campaign_id,
    )
    sent = failed = skipped = 0
    for row in rows:
        telegram_id = int(row["telegram_id"])
        # Release abandoned claims after a worker restart.
        await pool().execute(
            """DELETE FROM notification_deliveries
               WHERE telegram_id=$1 AND notification_type='x_views_admin_regift'
                 AND period_key=$2 AND sent_at IS NULL AND created_at<$3""",
            telegram_id, campaign_id, now - timedelta(minutes=10),
        )
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'x_views_admin_regift',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, campaign_id,
        )
        if claimed is None:
            skipped += 1
            continue
        days_left = max(1, int(((row["expires_at"] - now).total_seconds() + 86399) // 86400))
        try:
            await send_x_views_bonus_notice(bot, telegram_id, int(row["bonus_credits"]), days_left)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='x_views_admin_regift'
                     AND period_key=$2""",
                telegram_id, campaign_id,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[X_VIEWS_BONUS] Admin regift notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='x_views_admin_regift'
                     AND period_key=$2""",
                telegram_id, campaign_id,
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)

    pending = await pool().fetchval(
        """SELECT COUNT(*) FROM x_views_bonus_grants g
           WHERE g.campaign_id=$1 AND NOT EXISTS (
               SELECT 1 FROM notification_deliveries d
               WHERE d.telegram_id=g.telegram_id
                 AND d.notification_type='x_views_admin_regift'
                 AND d.period_key=$1 AND d.sent_at IS NOT NULL
           )""",
        campaign_id,
    )
    if int(pending or 0) == 0:
        await repository.set_bot_setting("x_views_admin_regift_pending_campaign", "")
    logger.info(
        "[X_VIEWS_BONUS] Admin regift delivery campaign=%s sent=%s failed=%s skipped=%s pending=%s",
        campaign_id, sent, failed, skipped, int(pending or 0),
    )


X_VIEWS_BONUS_EXPIRY_AT = datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc)


async def _run_x_views_bonus_expiry_notice(bot, now: datetime) -> None:
    """Expire X Views bonus grants and notify each affected user exactly once."""
    deadline = X_VIEWS_BONUS_EXPIRY_AT

    if now < deadline:
        await pool().execute(
            """UPDATE x_views_bonus_grants
               SET expires_at=$1
               WHERE remaining_credits>0 AND expires_at>$2 AND expires_at IS DISTINCT FROM $1""",
            deadline, now,
        )
        await pool().execute(
            """UPDATE x_views_bonus_accounts
               SET expires_at=$1,updated_at=NOW()
               WHERE remaining_credits>0 AND expires_at>$2 AND expires_at IS DISTINCT FROM $1""",
            deadline, now,
        )
        period_key = deadline.isoformat()
        await pool().execute(
            """DELETE FROM notification_deliveries
               WHERE notification_type='x_views_bonus_expiry'
                 AND sent_at IS NULL AND created_at<$1""",
            now - timedelta(minutes=10),
        )
        recipients = await pool().fetch(
            """SELECT g.telegram_id,SUM(g.remaining_credits)::bigint AS bonus_credits
               FROM x_views_bonus_grants g
               WHERE g.remaining_credits>0 AND g.expires_at=$1
               GROUP BY g.telegram_id
               ORDER BY g.telegram_id""",
            deadline,
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="Buy 𝕏 Views", callback_data="xviews:open"),
            InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
        ]])
        bot = BlockedUserCleanupBot(bot)
        sent = failed = skipped = 0
        for row in recipients:
            telegram_id = int(row["telegram_id"])
            amount = int(row["bonus_credits"] or 0)
            if amount <= 0:
                continue
            claimed = await pool().fetchval(
                """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
                   VALUES($1,'x_views_bonus_expiry',$2)
                   ON CONFLICT DO NOTHING RETURNING telegram_id""",
                telegram_id, period_key,
            )
            if claimed is None:
                skipped += 1
                continue
            message = (
                "<b>𝕏 Views Bonus Expiry Notice</b>\n\n"
                f"Your <b>{amount:,} 𝕏 Views bonus credits</b> will expire on "
                "<b>12 Dec 2026 at 00:00 UTC</b>.\n\n"
                "Use them before they expire. Your purchased credits will not be affected."
            )
            try:
                await bot.send_message(
                    telegram_id, message, parse_mode=ParseMode.HTML, reply_markup=keyboard
                )
                await pool().execute(
                    """UPDATE notification_deliveries SET sent_at=NOW()
                       WHERE telegram_id=$1 AND notification_type='x_views_bonus_expiry'
                         AND period_key=$2""",
                    telegram_id, period_key,
                )
                sent += 1
            except Exception:
                failed += 1
                logger.info("[X_VIEWS_BONUS] Expiry notice failed for %s", telegram_id, exc_info=True)
                await pool().execute(
                    """DELETE FROM notification_deliveries
                       WHERE telegram_id=$1 AND notification_type='x_views_bonus_expiry'
                         AND period_key=$2""",
                    telegram_id, period_key,
                )
            await asyncio.sleep(SEND_DELAY_SECONDS)
        logger.info(
            "[X_VIEWS_BONUS] Advance expiry notice deadline=%s sent=%s failed=%s skipped=%s",
            deadline.isoformat(), sent, failed, skipped,
        )
        return

    # Snapshot each user's unspent grant total before clearing it. Expired grants
    # remain unavailable by expires_at; only clear a user's grant rows after the
    # post-expiry message is successfully delivered, so Telegram failures retry.
    period_key = deadline.isoformat()
    await pool().execute(
        """DELETE FROM notification_deliveries
           WHERE notification_type='x_views_bonus_expired'
             AND sent_at IS NULL AND created_at<$1""",
        now - timedelta(minutes=10),
    )
    recipients = await pool().fetch(
        """SELECT g.telegram_id,SUM(g.remaining_credits)::bigint AS bonus_credits
           FROM x_views_bonus_grants g
           WHERE g.remaining_credits>0 AND g.expires_at<=$1
           GROUP BY g.telegram_id
           ORDER BY g.telegram_id""",
        now,
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
    ]])
    bot = BlockedUserCleanupBot(bot)
    sent = failed = skipped = 0
    for row in recipients:
        telegram_id = int(row["telegram_id"])
        amount = int(row["bonus_credits"] or 0)
        if amount <= 0:
            continue

        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'x_views_bonus_expired',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, period_key,
        )
        if claimed is None:
            already_sent = await pool().fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM notification_deliveries
                     WHERE telegram_id=$1 AND notification_type='x_views_bonus_expired'
                       AND period_key=$2 AND sent_at IS NOT NULL
                   )""",
                telegram_id, period_key,
            )
            if already_sent:
                await pool().execute(
                    """UPDATE x_views_bonus_grants SET remaining_credits=0
                       WHERE telegram_id=$1 AND remaining_credits>0 AND expires_at<=$2""",
                    telegram_id, now,
                )
                await pool().execute(
                    """UPDATE x_views_bonus_accounts
                       SET remaining_credits=0,updated_at=NOW()
                       WHERE telegram_id=$1 AND remaining_credits>0 AND expires_at<=$2""",
                    telegram_id, now,
                )
            skipped += 1
            continue

        message = (
            "<b>Unused 𝕏 Views Bonus Expired!</b>\n\n"
            f"Your <b>{amount:,} 𝕏 Views bonus credits</b> have expired.\n\n"
            "Your purchased credits remain safe and available."
        )
        try:
            await bot.send_message(
                telegram_id, message, parse_mode=ParseMode.HTML, reply_markup=keyboard
            )
        except Exception:
            failed += 1
            logger.info("[X_VIEWS_BONUS] Post-expiry notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='x_views_bonus_expired'
                     AND period_key=$2""",
                telegram_id, period_key,
            )
            await asyncio.sleep(SEND_DELAY_SECONDS)
            continue

        # Record delivery before balance cleanup. If cleanup fails, the next poll
        # sees the sent marker and safely completes cleanup without sending twice.
        await pool().execute(
            """UPDATE notification_deliveries SET sent_at=NOW()
               WHERE telegram_id=$1 AND notification_type='x_views_bonus_expired'
                 AND period_key=$2""",
            telegram_id, period_key,
        )
        await pool().execute(
            """UPDATE x_views_bonus_grants SET remaining_credits=0
               WHERE telegram_id=$1 AND remaining_credits>0 AND expires_at<=$2""",
            telegram_id, now,
        )
        await pool().execute(
            """UPDATE x_views_bonus_accounts
               SET remaining_credits=0,updated_at=NOW()
               WHERE telegram_id=$1 AND remaining_credits>0 AND expires_at<=$2""",
            telegram_id, now,
        )
        sent += 1
        await asyncio.sleep(SEND_DELAY_SECONDS)

    # Clear expired account-level balances too. Grant rows for failed Telegram
    # deliveries are retained until their notification succeeds on a later poll.
    await pool().execute(
        """UPDATE x_views_bonus_accounts
           SET remaining_credits=0,updated_at=NOW()
           WHERE remaining_credits>0 AND expires_at<=$1""",
        now,
    )
    logger.info(
        "[X_VIEWS_BONUS] Post-expiry notice deadline=%s sent=%s failed=%s skipped=%s",
        deadline.isoformat(), sent, failed, skipped,
    )


async def notification_worker(bot) -> None:
    bot = BlockedUserCleanupBot(bot)
    logger.info("[NOTIFICATIONS] Randomized notification worker started")
    try:
        claim = await pool().fetchval(
            """INSERT INTO bot_settings(key,value,updated_at)
               VALUES('credit_bonus_7d_retro_done','true',NOW())
               ON CONFLICT(key) DO NOTHING RETURNING value"""
        )
        if claim:
            await _retroactive_credit_bonus_today()
    except Exception:
        logger.exception("[NOTIFICATIONS] Retroactive campaign bonus failed")
        await pool().execute(
            "DELETE FROM bot_settings WHERE key='credit_bonus_7d_retro_done'"
        )
    while True:
        try:
            now = datetime.now(timezone.utc)
            await _send_missed_50_credit_regift_notices(bot, now)
            await _deliver_pending_admin_regift_notices(bot, now)
            await _run_x_views_bonus_campaign(bot, now)
            await _run_x_views_bonus_expiry_notice(bot, now)
            await _send_daily_views_recap_code_fix(bot)
            await _run_credit_bonus_campaign(bot, now)
            await _prepare_schedules(now)
            await _deliver_due(bot, now)
            await send_daily_campaign_if_due(bot, now)
            due_subscription_prompts = await pool().fetch(
                """SELECT u.telegram_id
                   FROM user_accounts u
                   LEFT JOIN subscription_prompt_deliveries d
                     ON d.telegram_id=u.telegram_id
                   WHERE u.account_status='active' AND u.role IN ('user','admin')
                     AND u.telegram_id <> ALL($1::bigint[])
                     AND (
                       u.created_at <= NOW()-INTERVAL '3 days'
                       OR (SELECT COUNT(*) FROM delivered_replies dr
                           WHERE dr.telegram_id=u.telegram_id) >= 300
                     )
                     AND (d.last_sent_at IS NULL
                          OR d.last_sent_at <= NOW()-INTERVAL '72 hours')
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
                   ORDER BY random() LIMIT 20""",
                list(get_settings().super_admin_ids),
            )
            for recipient in due_subscription_prompts:
                await subscriptions.deliver_subscription_prompt(
                    bot, int(recipient["telegram_id"])
                )
                await asyncio.sleep(SEND_DELAY_SECONDS)
            if random.random() < 0.04:
                recipients = await pool().fetch(
                    """SELECT u.telegram_id FROM user_accounts u
                       WHERE u.account_status='active' AND u.role='user'
                         AND NOT EXISTS (
                           SELECT 1 FROM user_subscriptions s
                           WHERE s.telegram_id=u.telegram_id AND s.status='active' AND s.expires_at>NOW()
                         )
                         AND NOT EXISTS (
                           SELECT 1 FROM subscription_whitelist w
                           WHERE w.telegram_id=u.telegram_id AND w.enabled=TRUE
                         )
                       ORDER BY random() LIMIT 20"""
                )
                for recipient in recipients:
                    await subscriptions.deliver_one_ad(bot, int(recipient["telegram_id"]))
                    await asyncio.sleep(SEND_DELAY_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[NOTIFICATIONS] Worker iteration failed")
        await asyncio.sleep(POLL_SECONDS)


async def send_comeback_broadcast(bot) -> dict[str, int]:
    """Send the comeback format only to accounts inactive for at least three days."""
    bot = BlockedUserCleanupBot(bot)
    now = datetime.now(timezone.utc)
    users = await pool().fetch(
        """SELECT ua.telegram_id,
                  COALESCE(MAX(dr.created_at), ua.created_at) AS last_reply
           FROM user_accounts ua
           LEFT JOIN delivered_replies dr ON dr.telegram_id=ua.telegram_id
           WHERE ua.account_status='active'
           GROUP BY ua.telegram_id, ua.created_at
           ORDER BY ua.telegram_id"""
    )
    sent = failed = skipped = 0
    for row in users:
        last_reply = row["last_reply"]
        if not last_reply:
            skipped += 1
            continue
        if last_reply.tzinfo is None:
            last_reply = last_reply.replace(tzinfo=timezone.utc)
        if last_reply > now - timedelta(days=3):
            skipped += 1
            continue
        try:
            await _send_comeback(bot, int(row["telegram_id"]), last_reply.isoformat())
            sent += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Comeback broadcast failed for %s", row["telegram_id"], exc_info=True)
        await asyncio.sleep(SEND_DELAY_SECONDS)
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def send_mode_discovery_broadcast(bot) -> dict[str, int]:
    """Manually broadcast mode discovery to all active non-Ultra users."""
    bot = BlockedUserCleanupBot(bot)
    users = await pool().fetch(
        """SELECT telegram_id FROM user_accounts
           WHERE account_status='active' ORDER BY telegram_id"""
    )
    sent = failed = skipped = 0
    for row in users:
        telegram_id = int(row["telegram_id"])
        try:
            delivered = await _send_mode_discovery(
                bot, telegram_id, slot=1, enforce_usage_threshold=False
            )
            if delivered:
                sent += 1
            else:
                skipped += 1
        except Exception:
            failed += 1
            logger.info("[NOTIFICATIONS] Mode discovery broadcast failed for %s", telegram_id, exc_info=True)
        await asyncio.sleep(SEND_DELAY_SECONDS)
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def _send_subscriber_allowance_catchup(bot) -> dict[str, int]:
    """Send today's missed allowance alert after a late deployment, without resetting credits."""
    bot = BlockedUserCleanupBot(bot)
    today = datetime.now(timezone.utc).date()
    subscribers = await pool().fetch(
        """SELECT us.telegram_id, us.daily_allowance,
                  dca.remaining AS current_remaining
           FROM user_subscriptions us
           JOIN user_accounts ua ON ua.telegram_id=us.telegram_id
           JOIN daily_credit_allowances dca
             ON dca.telegram_id=us.telegram_id AND dca.allowance_date=$1
           WHERE us.status='active' AND us.expires_at>NOW()
             AND ua.account_status='active'
             AND us.id=(SELECT MAX(s2.id) FROM user_subscriptions s2
                        WHERE s2.telegram_id=us.telegram_id
                          AND s2.status='active' AND s2.expires_at>NOW())
           ORDER BY us.telegram_id""",
        today,
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My persona", callback_data="user_persona:open"),
    ]])
    sent = failed = skipped = 0
    for row in subscribers:
        telegram_id = int(row["telegram_id"])
        # Preserve idempotency for users already notified by the previous
        # catch-up key before this deployment. Seed the shared key so the
        # midnight worker also recognizes that today's notice was delivered.
        legacy_catchup_sent = await pool().fetchval(
            """SELECT EXISTS(
                 SELECT 1 FROM notification_deliveries
                 WHERE telegram_id=$1
                   AND notification_type='subscriber_daily_allowance_catchup'
                   AND period_key=$2 AND sent_at IS NOT NULL
               )""",
            telegram_id, today.isoformat(),
        )
        if legacy_catchup_sent:
            await pool().execute(
                """INSERT INTO notification_deliveries(
                       telegram_id,notification_type,period_key,sent_at
                   ) VALUES($1,'subscriber_daily_allowance',$2,NOW())
                   ON CONFLICT DO NOTHING""",
                telegram_id, today.isoformat(),
            )
            skipped += 1
            continue
        claimed = await pool().fetchval(
            """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
               VALUES($1,'subscriber_daily_allowance',$2)
               ON CONFLICT DO NOTHING RETURNING telegram_id""",
            telegram_id, today.isoformat(),
        )
        if claimed is None:
            skipped += 1
            continue
        balance = max(0, int(row["current_remaining"] or 0))
        message = f"""🎉 Your daily subscriber allowance has been credited!

Your available allowance: <b>{balance:,} credits</b>

Enjoy your daily generations!"""
        try:
            await bot.send_message(telegram_id, message, parse_mode=ParseMode.HTML,
                                  reply_markup=keyboard)
            await pool().execute(
                """UPDATE notification_deliveries SET sent_at=NOW()
                   WHERE telegram_id=$1 AND notification_type='subscriber_daily_allowance'
                     AND period_key=$2""",
                telegram_id, today.isoformat(),
            )
            sent += 1
        except Exception:
            failed += 1
            logger.info("[SUBSCRIBER_ALLOWANCE] Catch-up notice failed for %s", telegram_id, exc_info=True)
            await pool().execute(
                """DELETE FROM notification_deliveries
                   WHERE telegram_id=$1 AND notification_type='subscriber_daily_allowance'
                     AND period_key=$2""",
                telegram_id, today.isoformat(),
            )
        await asyncio.sleep(SEND_DELAY_SECONDS)
    logger.info("[SUBSCRIBER_ALLOWANCE] Catch-up date=%s sent=%s failed=%s skipped=%s",
                today, sent, failed, skipped)
    return {"sent": sent, "failed": failed, "skipped": skipped}


async def subscriber_allowance_reset_worker(bot) -> None:
    # Deployment may happen after today's UTC reset; send the missed notice once.
    try:
        await _send_subscriber_allowance_catchup(bot)
    except Exception:
        logger.exception("[SUBSCRIBER_ALLOWANCE] Catch-up broadcast failed")
    """At 00:00 UTC, refresh active subscriber daily credits and notify them once."""
    bot = BlockedUserCleanupBot(bot)
    logger.info("[SUBSCRIBER_ALLOWANCE] Midnight reset worker started")
    while True:
        try:
            now = datetime.now(timezone.utc)
            next_reset = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                          + timedelta(days=1))
            await asyncio.sleep(max(1.0, (next_reset - now).total_seconds()))

            reset_date = datetime.now(timezone.utc).date()
            # Apply any scheduled allowance changes before issuing the new day's credits.
            await pool().execute(
                """UPDATE user_subscriptions
                   SET daily_allowance=pending_daily_allowance,
                       pending_daily_allowance=NULL,
                       pending_daily_allowance_date=NULL
                   WHERE status='active' AND expires_at>NOW()
                     AND pending_daily_allowance IS NOT NULL
                     AND pending_daily_allowance_date <= $1""",
                reset_date,
            )
            subscribers = await pool().fetch(
                """SELECT us.telegram_id, us.daily_allowance
                   FROM user_subscriptions us
                   JOIN user_accounts ua ON ua.telegram_id=us.telegram_id
                   WHERE us.status='active' AND us.expires_at>NOW()
                     AND ua.account_status='active'
                   AND us.id=(SELECT MAX(s2.id) FROM user_subscriptions s2
                              WHERE s2.telegram_id=us.telegram_id
                                AND s2.status='active' AND s2.expires_at>NOW())
                   ORDER BY us.telegram_id"""
            )
            sent = failed = skipped = 0
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success", text="My persona", callback_data="user_persona:open"),
            ]])
            for row in subscribers:
                telegram_id = int(row["telegram_id"])
                allowance = max(0, int(row["daily_allowance"] or 400))
                await pool().execute(
                    """INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                       VALUES($1,$2,$3)
                       ON CONFLICT(telegram_id) DO UPDATE SET
                         allowance_date=EXCLUDED.allowance_date,
                         remaining=EXCLUDED.remaining,updated_at=NOW()""",
                    telegram_id, reset_date, allowance,
                )
                claimed = await pool().fetchval(
                    """INSERT INTO notification_deliveries(telegram_id,notification_type,period_key)
                       VALUES($1,'subscriber_daily_allowance',$2)
                       ON CONFLICT DO NOTHING RETURNING telegram_id""",
                    telegram_id, reset_date.isoformat(),
                )
                if claimed is None:
                    skipped += 1
                    continue
                message = f"""🎉 Your daily subscriber allowance has been credited!

Your available allowance: <b>{allowance:,} credits</b>

Enjoy your daily generations!"""
                try:
                    await bot.send_message(telegram_id, message, parse_mode=ParseMode.HTML,
                                          reply_markup=keyboard)
                    await pool().execute(
                        """UPDATE notification_deliveries SET sent_at=NOW()
                           WHERE telegram_id=$1 AND notification_type='subscriber_daily_allowance'
                             AND period_key=$2""",
                        telegram_id, reset_date.isoformat(),
                    )
                    sent += 1
                except Exception:
                    failed += 1
                    logger.info("[SUBSCRIBER_ALLOWANCE] Notice failed for %s", telegram_id, exc_info=True)
                    await pool().execute(
                        """DELETE FROM notification_deliveries
                           WHERE telegram_id=$1 AND notification_type='subscriber_daily_allowance'
                             AND period_key=$2""",
                        telegram_id, reset_date.isoformat(),
                    )
                await asyncio.sleep(SEND_DELAY_SECONDS)
            logger.info("[SUBSCRIBER_ALLOWANCE] Reset date=%s sent=%s failed=%s skipped=%s",
                        reset_date, sent, failed, skipped)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[SUBSCRIBER_ALLOWANCE] Reset worker iteration failed")
            await asyncio.sleep(60)
