from __future__ import annotations

import asyncio
import html
import logging
from decimal import Decimal, InvalidOperation

from .config import get_settings
from .db import pool
from .owlet import OwletError, owlet_client
from .the_owlet import TheOwletError, the_owlet_client
from .rss import RssError, rss_client

logger = logging.getLogger(__name__)

LOW_BALANCE_THRESHOLD = Decimal("500")
CHECK_INTERVAL_SECONDS = 300
LOW_BALANCE_REMINDER_INTERVAL_HOURS = 12
DAILY_REPORT_INTERVAL_HOURS = 24

PROVIDERS = (
    ("the_owlet", "The-Owlet", the_owlet_client, TheOwletError),
    ("theowlet", "TheOwlet", owlet_client, OwletError),
    ("rss", "RSS · Really Simple Social", rss_client, RssError),
)


async def ensure_schema() -> None:
    await pool().execute(
        """
        CREATE TABLE IF NOT EXISTS provider_balance_initial_reports (
            admin_telegram_id BIGINT PRIMARY KEY,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    await pool().execute(
        """
        CREATE TABLE IF NOT EXISTS provider_balance_alert_state (
            provider_key TEXT NOT NULL,
            admin_telegram_id BIGINT NOT NULL,
            below_threshold BOOLEAN NOT NULL DEFAULT FALSE,
            balance_text TEXT,
            currency TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_alert_at TIMESTAMPTZ,
            PRIMARY KEY (provider_key, admin_telegram_id)
        )
        """
    )
    await pool().execute(
        "ALTER TABLE provider_balance_alert_state ADD COLUMN IF NOT EXISTS last_alert_at TIMESTAMPTZ"
    )

    await pool().execute(
        """
        CREATE TABLE IF NOT EXISTS reply_provider_balance_alert_state (
            provider_key TEXT PRIMARY KEY,
            balance_text TEXT,
            last_alert_at TIMESTAMPTZ
        )
        """
    )
    # Existing low-balance states have already received their first alert.
    # Use their last recorded observation as the reminder clock's starting point.
    await pool().execute(
        """UPDATE provider_balance_alert_state
           SET last_alert_at=updated_at
           WHERE below_threshold=TRUE AND last_alert_at IS NULL"""
    )


def _format_balance(data: dict) -> tuple[str, str]:
    raw_balance = data.get("balance", "Unavailable")
    currency = str(data.get("currency") or "Unknown").strip().upper()
    try:
        balance = Decimal(str(raw_balance))
        if not balance.is_finite():
            raise InvalidOperation
        balance_text = f"{balance:,.2f}"
    except (InvalidOperation, ValueError, TypeError):
        balance_text = str(raw_balance)
    return balance_text, currency


async def _fetch_provider(key: str, label: str, client, error_type) -> dict:
    try:
        data = await client.balance()
        balance_text, currency = _format_balance(data)
        return {
            "key": key, "label": label, "balance": balance_text,
            "currency": currency, "raw_balance": data.get("balance"),
            "error": None,
        }
    except Exception as exc:
        logger.warning("[PROVIDER_BALANCE] %s balance check failed: %s", label, exc)
        return {
            "key": key, "label": label, "balance": "Unavailable",
            "currency": "", "raw_balance": None,
            "error": str(exc)[:240] or error_type.__name__,
        }


def _daily_report_message(snapshots: list[dict]) -> str:
    lines = ["📊 <b>Daily Provider Balance Report</b>", ""]
    for item in snapshots:
        if item["error"]:
            value = f'<code>{html.escape(item["balance"])}</code>'
            note = f"\n   <i>{html.escape(item['error'])}</i>"
        else:
            value = f'<code>{html.escape(item["balance"])} {html.escape(item["currency"])}</code>'
            note = ""
        lines.append(f"<b>{html.escape(item['label'])}:</b> {value}{note}")
    lines.extend([
        "",
        "<b>Low balance threshold:</b> <code>₦500 NGN</code>",
        "<i>Next full report in 24 hours. Low-balance reminders are sent every 12 hours while a provider remains below threshold.</i>",
    ])
    return "\n".join(lines)


async def _send_daily_reports(bot, snapshots: list[dict], admin_ids: list[int]) -> None:
    message = _daily_report_message(snapshots)
    for admin_id in admin_ids:
        row = await pool().fetchrow(
            """SELECT sent_at FROM provider_balance_initial_reports
               WHERE admin_telegram_id=$1""",
            admin_id,
        )
        due = row is None or row["sent_at"] is None
        if not due:
            due = await pool().fetchval(
                """SELECT sent_at <= NOW() - ($2 * INTERVAL '1 hour')
                   FROM provider_balance_initial_reports
                   WHERE admin_telegram_id=$1""",
                admin_id, DAILY_REPORT_INTERVAL_HOURS,
            )
        if not due:
            continue
        try:
            await bot.send_message(
                admin_id, message, parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await pool().execute(
                """INSERT INTO provider_balance_initial_reports(admin_telegram_id, sent_at)
                   VALUES($1, NOW())
                   ON CONFLICT(admin_telegram_id) DO UPDATE SET sent_at=NOW()""",
                admin_id,
            )
        except Exception:
            logger.exception(
                "[PROVIDER_BALANCE] Daily report delivery failed for Super Admin %s",
                admin_id,
            )


async def _process_low_balance_alerts(bot, snapshots: list[dict], admin_ids: list[int]) -> None:
    for item in snapshots:
        # The ₦500 threshold is only meaningful for NGN balances.
        if item["error"] or item["currency"] != "NGN":
            continue
        try:
            balance = Decimal(str(item["raw_balance"]))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not balance.is_finite():
            continue

        is_below = balance < LOW_BALANCE_THRESHOLD
        for admin_id in admin_ids:
            state = await pool().fetchrow(
                """SELECT below_threshold, last_alert_at
                   FROM provider_balance_alert_state
                   WHERE provider_key=$1 AND admin_telegram_id=$2""",
                item["key"], admin_id,
            )
            was_below = bool(state["below_threshold"]) if state else False

            if not is_below:
                await pool().execute(
                    """INSERT INTO provider_balance_alert_state(
                           provider_key,admin_telegram_id,below_threshold,
                           balance_text,currency,updated_at,last_alert_at
                       ) VALUES($1,$2,FALSE,$3,'NGN',NOW(),NULL)
                       ON CONFLICT(provider_key,admin_telegram_id) DO UPDATE SET
                           below_threshold=FALSE,
                           balance_text=EXCLUDED.balance_text,
                           currency='NGN',
                           updated_at=NOW(),
                           last_alert_at=NULL""",
                    item["key"], admin_id, f"{balance:.2f}",
                )
                continue

            last_alert_at = state["last_alert_at"] if state else None
            due = (
                not was_below
                or last_alert_at is None
                or await pool().fetchval(
                    """SELECT $1::timestamptz <= NOW() - ($2 * INTERVAL '1 hour')""",
                    last_alert_at, LOW_BALANCE_REMINDER_INTERVAL_HOURS,
                )
            )

            alert_sent_at = last_alert_at
            if due:
                reminder_kind = "Initial alert" if not was_below else "12-hour reminder"
                message = (
                    "⚠️ <b>Provider Low Balance Alert</b>\n\n"
                    f"<b>Provider:</b> <code>{html.escape(item['label'])}</code>\n"
                    f"<b>Current Balance:</b> <code>₦{balance:,.2f}</code>\n"
                    "<b>Alert Threshold:</b> <code>₦500</code>\n"
                    f"<b>Reminder:</b> <code>{reminder_kind}</code>\n\n"
                    "<b>Status:</b> <code>Low Balance</code>\n\n"
                    "Please top up this provider to avoid service interruptions."
                )
                try:
                    await bot.send_message(admin_id, message, parse_mode="HTML")
                    alert_sent_at = None  # The database sets the authoritative send time.
                except Exception:
                    logger.exception(
                        "[PROVIDER_BALANCE] Low balance alert failed for %s / Super Admin %s",
                        item["key"], admin_id,
                    )

            await pool().execute(
                """INSERT INTO provider_balance_alert_state(
                       provider_key,admin_telegram_id,below_threshold,
                       balance_text,currency,updated_at,last_alert_at
                   ) VALUES($1,$2,TRUE,$3,'NGN',NOW(),
                            CASE WHEN $4 THEN NOW() ELSE NULL END)
                   ON CONFLICT(provider_key,admin_telegram_id) DO UPDATE SET
                       below_threshold=TRUE,
                       balance_text=EXCLUDED.balance_text,
                       currency='NGN',
                       updated_at=NOW(),
                       last_alert_at=CASE WHEN $4 THEN NOW()
                                          ELSE provider_balance_alert_state.last_alert_at END""",
                item["key"], admin_id, f"{balance:.2f}", due and alert_sent_at is None,
            )


async def provider_balance_monitor_worker(bot) -> None:
    """Send a daily all-provider report and independent 12-hour NGN low-balance reminders."""
    while True:
        try:
            admin_ids = sorted(int(value) for value in get_settings().super_admin_ids)
            snapshots = await asyncio.gather(*(
                _fetch_provider(key, label, client, error_type)
                for key, label, client, error_type in PROVIDERS
            ))
            if admin_ids:
                await _send_daily_reports(bot, snapshots, admin_ids)
                await _process_low_balance_alerts(bot, snapshots, admin_ids)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[PROVIDER_BALANCE] Monitoring cycle failed")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


REPLY_PROVIDER_BALANCE_ALERT_INTERVAL_HOURS = 12


async def _send_reply_provider_balance_alert(
    bot,
    *,
    provider_key: str,
    provider_label: str,
    balance_text: str,
    detail: str,
) -> None:
    """Notify Super Admins on low reply-data-provider balances, with a 12-hour cooldown."""
    row = await pool().fetchrow(
        """
        INSERT INTO reply_provider_balance_alert_state(
            provider_key, balance_text, last_alert_at
        )
        VALUES($1, $2, NOW())
        ON CONFLICT(provider_key) DO UPDATE SET
            balance_text=EXCLUDED.balance_text,
            last_alert_at=NOW()
        WHERE reply_provider_balance_alert_state.last_alert_at IS NULL
           OR reply_provider_balance_alert_state.last_alert_at
              <= NOW() - ($3 * INTERVAL '1 hour')
        RETURNING provider_key
        """,
        provider_key, balance_text, REPLY_PROVIDER_BALANCE_ALERT_INTERVAL_HOURS,
    )
    if not row:
        return

    message = (
        "⚠️ <b>Reply Provider Balance Alert</b>\n\n"
        f"<b>Provider:</b> <code>{html.escape(provider_label)}</code>\n"
        f"<b>Balance:</b> <code>{html.escape(balance_text)}</code>\n"
        f"<b>Status:</b> {html.escape(detail)}\n\n"
        "Please top up this provider or switch to the alternative API. "
        "Reply generation will continue normally."
    )
    for admin_id in sorted(int(value) for value in get_settings().super_admin_ids):
        try:
            await bot.send_message(admin_id, message, parse_mode="HTML")
        except Exception:
            logger.exception(
                "[REPLY_PROVIDER_BALANCE] Alert delivery failed for Super Admin %s",
                admin_id,
            )


async def _reset_reply_provider_balance_alert(provider_key: str) -> None:
    await pool().execute(
        """
        UPDATE reply_provider_balance_alert_state
        SET last_alert_at=NULL
        WHERE provider_key=$1
        """,
        provider_key,
    )


async def check_reply_generation_provider_balances() -> None:
    """Check SocialData before generation; check TwitterAPIs only when SocialData is empty."""
    from .twitter import SocialDataProvider, TwitterAPIsProvider
    from aiogram import Bot

    settings = get_settings()
    admin_ids = sorted(int(value) for value in settings.super_admin_ids)
    if not admin_ids:
        return

    socialdata = SocialDataProvider()
    if not socialdata.configured:
        return

    try:
        social_balance = await socialdata.balance()
        social_value = Decimal(str(social_balance.get("balance")))
        if not social_value.is_finite():
            raise InvalidOperation
    except Exception as exc:
        logger.warning("[REPLY_PROVIDER_BALANCE] SocialData check failed: %s", exc)
        return

    bot = Bot(token=settings.BOT_TOKEN)
    try:
        if social_value < Decimal("0.02"):
            await _send_reply_provider_balance_alert(
                bot,
                provider_key="socialdata",
                provider_label="SocialData",
                balance_text=f"${social_value:,.4f} USD",
                detail="Below the $0.02 warning threshold.",
            )
        else:
            await _reset_reply_provider_balance_alert("socialdata")

        if social_value <= 0:
            twitterapis = TwitterAPIsProvider()
            if twitterapis.configured:
                try:
                    fallback_balance = await twitterapis.balance()
                    credits = Decimal(str(fallback_balance.get("balance")))
                    if not credits.is_finite():
                        raise InvalidOperation
                except Exception as exc:
                    logger.warning("[REPLY_PROVIDER_BALANCE] TwitterAPIs.com check failed: %s", exc)
                else:
                    if credits <= 0:
                        await _send_reply_provider_balance_alert(
                            bot,
                            provider_key="twitterapis",
                            provider_label="TwitterAPIs.com",
                            balance_text=f"{credits:,.0f} credits remaining",
                            detail="No API credits remaining.",
                        )
                    else:
                        await _reset_reply_provider_balance_alert("twitterapis")
    finally:
        await bot.session.close()
