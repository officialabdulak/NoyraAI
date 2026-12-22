from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

import uvicorn
from aiogram import Bot
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import FastAPI

from .api import router as api_router
from .bot import build_dispatcher, feedback_prompt_worker, ensure_durable_batch_schema, restore_durable_link_batches, restore_durable_x_views_sessions, restore_native_gas_quote_sessions, recover_recent_signup_admin_alerts, recover_today_referral_signup_notifications, _send_recovery_alert_once, gas_reconciliation_worker
from .config import get_settings
from .secure_config import load_encrypted_settings, set_encrypted_setting
from .db import close, connect, pool
from .payments import payment_service
from .paystack import paystack_service
from .notifications import notification_worker, subscriber_allowance_reset_worker
from .referral_campaigns import ensure_schema as ensure_referral_campaign_schema
from .trial_credits import (expire_legacy_signup_trials, expire_legacy_referral_admin_gifts, trial_expiry_worker)
from .blocked_users import cleanup_historical_blocked_users
from . import subscriptions, x_identity
from .raid_reader import raid_reader_worker
from .volboo import volboo_event_worker, volboo_service
from .weekend_broadcast import weekend_broadcast_worker
from .feature_announcement import feature_announcement_worker
from .noyra_engage_broadcast import noyra_engage_broadcast_worker
from .x_views_delivery import x_views_delivery_worker
from . import bookmarks as x_bookmarks
from . import likes as x_likes
from . import repost as x_repost
from .order_notification_replay import ensure_missed_alert_replay_jobs, missed_alert_replay_worker
from .feature_vote import ensure_schema as ensure_feature_vote_schema, vote_broadcast_worker
from .provider_balance_monitor import ensure_schema as ensure_provider_balance_schema, provider_balance_monitor_worker


settings = get_settings()


class _BelowErrorFilter(logging.Filter):
    """Keep routine and warning logs on stdout."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.ERROR


class _ErrorAndAboveFilter(logging.Filter):
    """Send genuine errors and critical failures to stderr."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.ERROR


def _configure_logging() -> None:
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    normal_handler = logging.StreamHandler(sys.stdout)
    normal_handler.setLevel(level)
    normal_handler.setFormatter(formatter)
    normal_handler.addFilter(_BelowErrorFilter())

    error_handler = logging.StreamHandler(sys.stderr)
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(formatter)
    error_handler.addFilter(_ErrorAndAboveFilter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(normal_handler)
    root_logger.addHandler(error_handler)
    root_logger.setLevel(level)

    # Uvicorn normally installs its own stderr handlers. Let its messages
    # use the same severity-based stdout/stderr routing as the rest of Noyra.
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(logger_name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(level)


_configure_logging()

logger = logging.getLogger(__name__)

bot: Bot | None = None
dp = build_dispatcher()

polling_task: asyncio.Task | None = None
notification_task: asyncio.Task | None = None
subscriber_allowance_task: asyncio.Task | None = None
trial_expiry_task: asyncio.Task | None = None
command_registration_task: asyncio.Task | None = None
raid_reader_task: asyncio.Task | None = None
volboo_event_task: asyncio.Task | None = None
weekend_broadcast_task: asyncio.Task | None = None
feature_announcement_task: asyncio.Task | None = None
noyra_engage_broadcast_task: asyncio.Task | None = None
x_views_delivery_task: asyncio.Task | None = None
bookmarks_delivery_task: asyncio.Task | None = None
likes_delivery_task: asyncio.Task | None = None
repost_delivery_task: asyncio.Task | None = None
missed_alert_replay_task: asyncio.Task | None = None
feedback_prompt_task: asyncio.Task | None = None
paystack_checkout_cleanup_task: asyncio.Task | None = None
purchase_alert_task: asyncio.Task | None = None
signup_alert_task: asyncio.Task | None = None
feature_vote_task: asyncio.Task | None = None
x_identity_task: asyncio.Task | None = None
provider_balance_task: asyncio.Task | None = None

# Temporarily pause Raid Reader while investigating NoyraAI memory restarts.
RAID_READER_ENABLED = False
gas_reconciliation_task: asyncio.Task | None = None


async def _register_bot_commands_until_success() -> None:
    """Register Telegram commands without making bot startup depend on Telegram availability."""
    commands = [
        BotCommand(command="start", description="Open your Noyra dashboard"),
        BotCommand(command="help", description="Get help using Noyra AI"),
        BotCommand(command="credits", description="View your credits and daily free allowance"),
        BotCommand(command="purchase", description="Buy Noyra credits"),
        BotCommand(command="referral", description="Get your referral link and rewards"),
        BotCommand(command="gift", description="Gift transferable credits to a friend"),
        BotCommand(command="support", description="Contact Noyra Support"),
    ]
    retry_delay = 15
    while True:
        try:
            await bot.set_my_commands(commands, request_timeout=10)
            logger.info("Telegram bot commands registered successfully")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Telegram command registration failed; bot startup will continue "
                "and registration will retry in %s seconds: %s",
                retry_delay,
                exc,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 300)



async def _paystack_checkout_cleanup_worker() -> None:
    """Clean up completed and expired payment checkout screens without losing late deposits."""
    while True:
        try:
            deleted = await paystack_service.delete_unremoved_paid_checkout_messages(bot)
            naira_closed = await paystack_service.close_expired_checkouts()
            crypto_result = await payment_service.release_expired_empty_checkouts()
            if deleted:
                logger.info("Deleted %s previously paid Naira checkout message(s)", deleted)
            if naira_closed or crypto_result["released"]:
                logger.info(
                    "Expired checkout cleanup: Naira closed=%s, Crypto closed=%s, "
                    "funded Crypto retained=%s, unresolved Crypto retained=%s",
                    naira_closed, crypto_result["released"],
                    crypto_result["funded"], crypto_result["unresolved"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Payment checkout cleanup pass failed")
        await asyncio.sleep(60)


async def _deliver_crypto_wallet_reset_notices(active_bot) -> None:
    """Deliver one-time crypto checkout reset notices with durable retries."""
    state = await pool().fetchrow(
        """SELECT deactivated_orders,processing_orders,unlinked_orders
           FROM crypto_wallet_checkout_reset_state
           WHERE reset_key='wallet_generation_reset_v1' AND completed_at IS NOT NULL"""
    )
    if not state:
        return

    user_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="My Credits", callback_data="credits:open"),
        InlineKeyboardButton(text="My Dashboard", callback_data="user_dashboard:open"),
    ]])
    user_notice = (
        "<b>Crypto checkout update</b>\n\n"
        "Your previous checkout has been closed for new payments. Your payment history "
        "and credits have not been changed.\n\n"
        "If you already sent funds to an earlier deposit address, use that order's "
        "<b>I Paid</b> button so Noyra can still verify it. Please do not send another "
        "payment to an old address.\n\n"
        "For a new purchase, open <b>My Credits</b> and choose <b>Crypto Pay</b>. "
        "Noyra will create your new permanent deposit address when you start that checkout."
    )
    users = await pool().fetch(
        """SELECT telegram_id FROM crypto_wallet_reset_user_notices
           WHERE sent_at IS NULL
             AND (attempts=0 OR updated_at<=NOW()-INTERVAL '1 minute')
           ORDER BY telegram_id LIMIT 100"""
    )
    for row in users:
        telegram_id = int(row["telegram_id"])
        try:
            await active_bot.send_message(
                telegram_id, user_notice, parse_mode="HTML",
                reply_markup=user_keyboard, disable_web_page_preview=True,
            )
        except Exception as exc:
            await pool().execute(
                """UPDATE crypto_wallet_reset_user_notices
                   SET attempts=attempts+1,last_error=$2,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id, str(exc)[:500],
            )
        else:
            await pool().execute(
                """UPDATE crypto_wallet_reset_user_notices
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id,
            )

    for admin_id in settings.super_admin_ids:
        await pool().execute(
            """INSERT INTO crypto_wallet_reset_admin_notices(telegram_id)
               VALUES($1) ON CONFLICT(telegram_id) DO NOTHING""",
            int(admin_id),
        )
    admins = await pool().fetch(
        """SELECT telegram_id FROM crypto_wallet_reset_admin_notices
           WHERE sent_at IS NULL
             AND (attempts=0 OR updated_at<=NOW()-INTERVAL '1 minute')
           ORDER BY telegram_id"""
    )
    admin_notice = (
        "<b>Crypto wallet reset completed</b>\n\n"
        f"Checkout sessions deactivated: <b>{int(state['deactivated_orders'])}</b>\n"
        f"Payment orders left processing: <b>{int(state['processing_orders'])}</b>\n"
        f"Unlinked historical orders retained: <b>{int(state['unlinked_orders'])}</b>\n\n"
        "Legacy wallet records and payment history were preserved for recovery only; no legacy "
        "address will be issued for a new checkout. New permanent wallets are generated "
        "lazily, only when a user starts a new Crypto Pay checkout. No wallets were pre-created."
    )
    for row in admins:
        telegram_id = int(row["telegram_id"])
        try:
            await active_bot.send_message(
                telegram_id, admin_notice, parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await pool().execute(
                """UPDATE crypto_wallet_reset_admin_notices
                   SET attempts=attempts+1,last_error=$2,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id, str(exc)[:500],
            )
        else:
            await pool().execute(
                """UPDATE crypto_wallet_reset_admin_notices
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id,
            )


async def _deliver_crypto_test_order_cleanup_notices(active_bot) -> None:
    """Notify the alt test account and Super Admins after its old order is closed."""
    state = await pool().fetchrow(
        """SELECT order_id,telegram_id,completed_at FROM crypto_test_order_cleanup_state
           WHERE reset_key='alt_test_usdt_05_v1' AND completed_at IS NOT NULL"""
    )
    if not state:
        return

    for admin_id in settings.super_admin_ids:
        await pool().execute(
            """INSERT INTO crypto_test_order_cleanup_admin_notices(telegram_id)
               VALUES($1) ON CONFLICT(telegram_id) DO NOTHING""",
            int(admin_id),
        )

    user_rows = await pool().fetch(
        """SELECT telegram_id FROM crypto_test_order_cleanup_user_notices
           WHERE sent_at IS NULL AND (attempts=0 OR updated_at<=NOW()-INTERVAL '1 minute')
           ORDER BY telegram_id"""
    )
    user_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="My Credits", callback_data="credits:open"),
        InlineKeyboardButton(text="My Dashboard", callback_data="user_dashboard:open"),
    ]])
    user_text = (
        "<b>Crypto test checkout cleared</b>\n\n"
        "Your old 0.5 USDT test checkout has been cancelled and closed. "
        "Please do not send funds to its old deposit address.\n\n"
        "To test Crypto Pay again, open <b>My Credits</b> and start a new Crypto Pay checkout. "
        "Noyra will issue a fresh permanent deposit address."
    )
    for row in user_rows:
        telegram_id = int(row["telegram_id"])
        try:
            await active_bot.send_message(
                telegram_id, user_text, parse_mode="HTML",
                reply_markup=user_keyboard, disable_web_page_preview=True,
            )
        except Exception as exc:
            await pool().execute(
                """UPDATE crypto_test_order_cleanup_user_notices
                   SET attempts=attempts+1,last_error=$2,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id, str(exc)[:500],
            )
        else:
            await pool().execute(
                """UPDATE crypto_test_order_cleanup_user_notices
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id,
            )

    admins = await pool().fetch(
        """SELECT telegram_id FROM crypto_test_order_cleanup_admin_notices
           WHERE sent_at IS NULL AND (attempts=0 OR updated_at<=NOW()-INTERVAL '1 minute')
           ORDER BY telegram_id"""
    )
    admin_text = (
        "<b>Alt-account crypto test order cleared</b>\n\n"
        "The explicitly approved 0.5 USDT USDT test order was marked expired and its checkout slot closed. "
        "No sweep, refund, or credit was issued; the 0.5 USDT test amount is being sacrificed. "
        "The historical order row remains for audit, and other payment records and user credits were untouched.\n\n"
        "The alt account can now start a fresh Crypto Pay checkout to verify its new permanent deposit address."
    )
    for row in admins:
        telegram_id = int(row["telegram_id"])
        try:
            await active_bot.send_message(
                telegram_id, admin_text, parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await pool().execute(
                """UPDATE crypto_test_order_cleanup_admin_notices
                   SET attempts=attempts+1,last_error=$2,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id, str(exc)[:500],
            )
        else:
            await pool().execute(
                """UPDATE crypto_test_order_cleanup_admin_notices
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()
                   WHERE telegram_id=$1 AND sent_at IS NULL""",
                telegram_id,
            )


async def signup_alert_recovery_worker(active_bot) -> None:
    """Retry signup alerts that failed during /start or while Telegram was unavailable."""
    logger.info("Signup alert recovery worker started")
    while True:
        try:
            recovered = await recover_recent_signup_admin_alerts(active_bot, limit=100)
            if recovered:
                logger.info("Signup alert recovery delivered alerts for %s user(s)", recovered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Signup alert recovery pass failed; will retry")
        await asyncio.sleep(30)


async def purchase_alert_worker(active_bot) -> None:
    """Deliver purchase alerts and user receipts promptly, with DB-backed deduplication."""
    logger.info("Purchase notification worker started")
    while True:
        try:
            await _deliver_crypto_wallet_reset_notices(active_bot)
            await _deliver_crypto_test_order_cleanup_notices(active_bot)
            paystack_admin = await paystack_service.notify_unalerted_paid_transactions(active_bot)
            paystack_users = await paystack_service.notify_unnotified_paid_transactions(active_bot)
            crypto_admin = await payment_service.notify_unalerted_swept_payments(active_bot)
            crypto_users = await payment_service.notify_unnotified_swept_payments(active_bot)
            referral_commissions = await payment_service.notify_unalerted_referral_commissions(active_bot)
            volboo_admin = await volboo_service.notify_unalerted_processed_events(active_bot)
            total = paystack_admin + paystack_users + crypto_admin + crypto_users + referral_commissions + volboo_admin
            if total:
                logger.info(
                    "Purchase notifications delivered: Paystack admin=%s user=%s; Crypto admin=%s user=%s; referral commissions=%s; Volboo admin=%s",
                    paystack_admin, paystack_users, crypto_admin, crypto_users, referral_commissions, volboo_admin,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Purchase notification pass failed; will retry")
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, polling_task, notification_task, subscriber_allowance_task, command_registration_task, trial_expiry_task, raid_reader_task, volboo_event_task, weekend_broadcast_task, feature_announcement_task, noyra_engage_broadcast_task, x_views_delivery_task, bookmarks_delivery_task, likes_delivery_task, repost_delivery_task, missed_alert_replay_task, feedback_prompt_task, paystack_checkout_cleanup_task, purchase_alert_task, signup_alert_task, feature_vote_task, x_identity_task, provider_balance_task, gas_reconciliation_task

    logger.info("Starting Noyra AI...")

    await connect(settings.DATABASE_URL)
    await ensure_provider_balance_schema()
    await x_bookmarks.ensure_schema()
    await x_likes.ensure_schema()
    await x_repost.ensure_schema()
    await ensure_missed_alert_replay_jobs()
    environment_bot_token = os.environ.get("BOT_TOKEN", "").strip()
    await load_encrypted_settings()
    # One-time pricing migration: move new Naira checkouts from the legacy
    # ₦1,450/USD rate to ₦1,500/USD. Existing checkout rows retain their
    # stored rate snapshot and are not changed.
    try:
        from decimal import Decimal
        if Decimal(str(settings.PAYSTACK_NGN_PER_USD or "0")) == Decimal("1450"):
            await set_encrypted_setting("PAYSTACK_NGN_PER_USD", "1500")
            logger.info("Migrated Paystack NGN/USD rate from 1450 to 1500 for new checkouts")
    except Exception:
        logger.exception("Could not migrate Paystack NGN/USD rate; existing setting was preserved")
    # Wallet encryption is permanent: startup must never generate or rotate this key.
    payment_service.refresh_from_settings()
    await paystack_service.ensure_schema()
    await payment_service.ensure_admin_notification_schema()
    _configure_logging()
    if not settings.BOT_TOKEN.strip() or settings.BOT_TOKEN.strip() == "0":
        raise RuntimeError(
            "BOT_TOKEN is missing or still set to placeholder 0. "
            "Set the current Telegram bot token in Railway variables."
        )
    bot = Bot(token=settings.BOT_TOKEN)
    try:
        restored_gas_quotes = await restore_native_gas_quote_sessions(bot)
        logger.info("Restored %s active native Gas quote refresh session(s)", restored_gas_quotes)
    except Exception:
        logger.exception("Could not restore active native Gas quote refresh sessions")
    # Only promote a Railway-supplied token to the encrypted recovery copy
    # after Telegram validates it. If validation fails, the prior DB backup
    # remains untouched and startup fails safely rather than replacing it.
    if environment_bot_token and environment_bot_token != "0":
        try:
            await bot.get_me()
        except Exception:
            await bot.session.close()
            logger.exception("Railway BOT_TOKEN could not be validated; encrypted backup was not changed")
            raise RuntimeError("Railway BOT_TOKEN is invalid or Telegram is unavailable; encrypted backup was preserved.") from None
        from .secure_config import persist_bot_token
        await persist_bot_token(environment_bot_token)
    app.state.bot = bot
    missed_alert_replay_task = asyncio.create_task(
        missed_alert_replay_worker(bot),
        name="noyra-missed-boost-alert-replay",
    )
    try:
        recovered = await paystack_service.notify_unnotified_paid_transactions(bot)
        if recovered:
            logger.info('Recovered %s previously paid Naira purchase notification(s)', recovered)
    except Exception:
        logger.exception('Could not recover previously paid Naira purchase notifications')
    payment_service.refresh_from_settings()
    await subscriptions.ensure_schema()
    await x_identity.ensure_schema()
    await ensure_durable_batch_schema()
    await ensure_feature_vote_schema()
    try:
        recovered_signups = await recover_recent_signup_admin_alerts(bot, limit=100)
        logger.info("Recovered missed recent Super Admin signup alerts: %s", recovered_signups)
    except Exception:
        logger.exception("Could not recover missed recent Super Admin signup alerts")
    try:
        recovered_referrals = await recover_today_referral_signup_notifications(bot, limit=500)
        logger.info("Delivered updated referral signup alerts for today's referrals: %s", recovered_referrals)
    except Exception:
        logger.exception("Could not deliver updated referral signup alerts for today's referrals")
    restored_batches = await restore_durable_link_batches(bot)
    logger.info("Restored %s durable link batch(es) after startup", restored_batches)
    try:
        await _send_recovery_alert_once(bot)
    except Exception:
        logger.exception("Could not send one-time reply generation recovery alert; will not interrupt startup")
    restored_x_views = await restore_durable_x_views_sessions(bot)
    logger.info("Restored %s durable X Views checkout session(s) after startup", restored_x_views)
    await ensure_referral_campaign_schema()
    await expire_legacy_signup_trials(bot)
    await expire_legacy_referral_admin_gifts(bot)
    await cleanup_historical_blocked_users(bot)
    await payment_service.seed_default_methods()
    try:
        test_order_cleanup = await payment_service.clear_alt_test_order_once()
        logger.info("Alt-account crypto test order cleanup: %s", test_order_cleanup)
    except Exception:
        logger.exception("Alt-account crypto test order cleanup failed; target order was not intentionally changed")
    try:
        checkout_reset = await payment_service.reset_legacy_checkout_sessions()
        logger.info(
            "Crypto checkout reset: already_done=%s deactivated=%s processing=%s unlinked=%s users=%s",
            checkout_reset.get("already_done", False),
            checkout_reset.get("deactivated", 0),
            checkout_reset.get("processing", 0),
            checkout_reset.get("unlinked", 0),
            checkout_reset.get("users", 0),
        )
    except Exception:
        logger.exception("Crypto checkout reset failed; old checkout sessions were not intentionally changed")
    try:
        naira_alerts = await paystack_service.notify_unalerted_paid_transactions(bot)
        crypto_alerts = await payment_service.notify_unalerted_swept_payments(bot)
        logger.info("Recovered historical Super Admin purchase alerts: %s Naira, %s Crypto", naira_alerts, crypto_alerts)
    except Exception:
        logger.exception("Could not recover historical Super Admin purchase alerts")
    try:
        deleted_checkouts = await paystack_service.delete_unremoved_paid_checkout_messages(bot)
        logger.info("Recovered paid Naira checkout-message deletions: %s", deleted_checkouts)
    except Exception:
        logger.exception("Could not recover paid Naira checkout-message deletions")
    paystack_checkout_cleanup_task = asyncio.create_task(
        _paystack_checkout_cleanup_worker(),
        name="noyra-paystack-checkout-cleanup",
    )
    gas_reconciliation_task = asyncio.create_task(
        gas_reconciliation_worker(bot),
        name="noyra-gas-purchase-reconciliation",
    )
    volboo_event_task = asyncio.create_task(volboo_event_worker(), name="noyra-volboo-payment-events")
    purchase_alert_task = asyncio.create_task(
        purchase_alert_worker(bot),
        name="noyra-purchase-alerts",
    )
    signup_alert_task = asyncio.create_task(
        signup_alert_recovery_worker(bot),
        name="noyra-signup-alert-recovery",
    )
    feature_vote_task = asyncio.create_task(
        vote_broadcast_worker(bot),
        name="noyra-feature-vote-broadcast",
    )
    command_registration_task = asyncio.create_task(
        _register_bot_commands_until_success(),
        name="noyra-telegram-command-registration",
    )

    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            handle_signals=False,
        ),
        name="noyra-telegram-polling",
    )

    logger.info("Noyra AI polling started")
    # Oaak.eth and VIP run in independent Railway services.
    # Raid Reader is temporarily paused while investigating memory usage.
    if RAID_READER_ENABLED:
        raid_reader_task = asyncio.create_task(raid_reader_worker(bot), name="noyra-raid-reader")
    else:
        logger.warning("Raid Reader is temporarily paused for memory investigation.")
    notification_task = asyncio.create_task(
        notification_worker(bot),
        name="noyra-random-notifications",
    )
    trial_expiry_task = asyncio.create_task(
        trial_expiry_worker(bot),
        name="noyra-trial-credit-expiry",
    )
    subscriber_allowance_task = asyncio.create_task(
        subscriber_allowance_reset_worker(bot),
        name="noyra-subscriber-allowance-reset",
    )

    weekend_broadcast_task = asyncio.create_task(
        weekend_broadcast_worker(bot),
        name="noyra-weekend-broadcast",
    )
    feature_announcement_task = asyncio.create_task(
        feature_announcement_worker(bot),
        name="noyra-feature-announcement",
    )
    noyra_engage_broadcast_task = asyncio.create_task(
        noyra_engage_broadcast_worker(bot),
        name="noyra-engage-broadcast",
    )
    x_views_delivery_task = asyncio.create_task(
        x_views_delivery_worker(bot),
        name="noyra-x-views-delivery",
    )

    bookmarks_delivery_task = asyncio.create_task(
        x_bookmarks.bookmarks_delivery_worker(bot),
        name="noyra-x-bookmarks-delivery",
    )

    likes_delivery_task = asyncio.create_task(
        x_likes.likes_delivery_worker(bot),
        name="noyra-x-likes-delivery",
    )

    repost_delivery_task = asyncio.create_task(
        x_repost.repost_delivery_worker(bot),
        name="noyra-x-repost-delivery",
    )

    feedback_prompt_task = asyncio.create_task(
        feedback_prompt_worker(bot),
        name="noyra-feedback-prompts",
    )

    # X subscriber identity verification is temporarily paused to reduce paid X API usage.
    # Keep X account linking and subscriber allowance/billing workers running.
    # Resume by restoring the x_identity_worker task below.

    provider_balance_task = asyncio.create_task(
        provider_balance_monitor_worker(bot),
        name="noyra-provider-balance-monitor",
    )

    try:
        yield

    finally:
        logger.info("Stopping Noyra AI...")

        if polling_task and not polling_task.done():
            polling_task.cancel()

            try:
                await polling_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Telegram polling task stopped with an error"
                )

        polling_task = None

        if raid_reader_task and not raid_reader_task.done():
            raid_reader_task.cancel()
            try:
                await raid_reader_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Raid Reader task stopped with an error")
        raid_reader_task = None

        if volboo_event_task and not volboo_event_task.done():
            volboo_event_task.cancel()
            try:
                await volboo_event_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Volboo payment event worker stopped with an error")
        volboo_event_task = None

        if command_registration_task and not command_registration_task.done():
            command_registration_task.cancel()
            try:
                await command_registration_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Telegram command registration task stopped with an error")
        command_registration_task = None

        if notification_task and not notification_task.done():
            notification_task.cancel()
            try:
                await notification_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Notification worker stopped with an error")
        notification_task = None

        if trial_expiry_task and not trial_expiry_task.done():
            trial_expiry_task.cancel()
            try:
                await trial_expiry_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Trial credit expiry worker stopped with an error")
        trial_expiry_task = None

        if subscriber_allowance_task and not subscriber_allowance_task.done():
            subscriber_allowance_task.cancel()
            try:
                await subscriber_allowance_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Subscriber allowance reset task stopped with an error")
        subscriber_allowance_task = None

        if weekend_broadcast_task and not weekend_broadcast_task.done():
            weekend_broadcast_task.cancel()
            try:
                await weekend_broadcast_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Weekend broadcast task stopped with an error")
        weekend_broadcast_task = None

        if feature_announcement_task and not feature_announcement_task.done():
            feature_announcement_task.cancel()
            try:
                await feature_announcement_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Feature announcement task stopped with an error")
        feature_announcement_task = None

        if noyra_engage_broadcast_task and not noyra_engage_broadcast_task.done():
            noyra_engage_broadcast_task.cancel()
            try:
                await noyra_engage_broadcast_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Noyra Engage broadcast task stopped with an error")
        noyra_engage_broadcast_task = None

        if x_views_delivery_task and not x_views_delivery_task.done():
            x_views_delivery_task.cancel()
            try:
                await x_views_delivery_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("X Views delivery worker stopped with an error")
        x_views_delivery_task = None

        if bookmarks_delivery_task and not bookmarks_delivery_task.done():
            bookmarks_delivery_task.cancel()
            try:
                await bookmarks_delivery_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("X Bookmarks delivery worker stopped with an error")
        bookmarks_delivery_task = None

        if likes_delivery_task and not likes_delivery_task.done():
            likes_delivery_task.cancel()
            try:
                await likes_delivery_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("X Likes delivery worker stopped with an error")
        likes_delivery_task = None

        if repost_delivery_task and not repost_delivery_task.done():
            repost_delivery_task.cancel()
            try:
                await repost_delivery_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("X Repost delivery worker stopped with an error")
        repost_delivery_task = None

        if missed_alert_replay_task and not missed_alert_replay_task.done():
            missed_alert_replay_task.cancel()
            try:
                await missed_alert_replay_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Missed boost alert replay task stopped with an error")
        missed_alert_replay_task = None

        if feedback_prompt_task and not feedback_prompt_task.done():
            feedback_prompt_task.cancel()
            try:
                await feedback_prompt_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Feedback prompt worker stopped with an error")
        feedback_prompt_task = None

        if x_identity_task and not x_identity_task.done():
            x_identity_task.cancel()
            try:
                await x_identity_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("X identity verification worker stopped with an error")
        x_identity_task = None

        if provider_balance_task and not provider_balance_task.done():
            provider_balance_task.cancel()
            try:
                await provider_balance_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Provider balance monitor stopped with an error")
        provider_balance_task = None

        if paystack_checkout_cleanup_task and not paystack_checkout_cleanup_task.done():
            paystack_checkout_cleanup_task.cancel()
            try:
                await paystack_checkout_cleanup_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Paystack checkout cleanup task stopped with an error")
        paystack_checkout_cleanup_task = None

        if gas_reconciliation_task and not gas_reconciliation_task.done():
            gas_reconciliation_task.cancel()
            try:
                await gas_reconciliation_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Gas purchase reconciliation worker stopped with an error")
        gas_reconciliation_task = None

        if purchase_alert_task and not purchase_alert_task.done():
            purchase_alert_task.cancel()
            try:
                await purchase_alert_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Purchase alert task stopped with an error")
        purchase_alert_task = None

        if signup_alert_task and not signup_alert_task.done():
            signup_alert_task.cancel()
            try:
                await signup_alert_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Signup alert recovery task stopped with an error")
        signup_alert_task = None

        if feature_vote_task and not feature_vote_task.done():
            feature_vote_task.cancel()
            try:
                await feature_vote_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Feature vote broadcast worker stopped with an error")
        feature_vote_task = None

        try:
            if bot is not None:
                await bot.session.close()
        except Exception:
            logger.exception(
                "Failed to close Telegram bot session cleanly"
            )

        try:
            await close()
        except Exception:
            logger.exception(
                "Failed to close database pool cleanly"
            )

        bot = None
        logger.info("Noyra AI stopped")


app = FastAPI(
    title="Noyra AI",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(api_router)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "noyra-ai",
    }


def run() -> None:
    port = int(
        os.getenv(
            "PORT",
            "8000",
        )
    )

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level=settings.LOG_LEVEL.lower(),
        # We configure all log handlers above so INFO/WARNING go to stdout
        # and ERROR/CRITICAL go to stderr for correct Railway severity.
        log_config=None,
    )


if __name__ == "__main__":
    run()
