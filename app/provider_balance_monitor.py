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

PROVIDERS = (
    ("the_owlet", "The-Owlet", the_owlet_client, TheOwletError),
    ("theowlet", "TheOwlet", the_owlet_client, TheOwletError),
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
            PRIMARY KEY (provider_key, admin_telegram_id)
        )
        """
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


async def _send_initial_reports(bot, snapshots: list[dict], admin_ids: list[int]) -> None:
    rows = await pool().fetch(
        "SELECT admin_telegram_id FROM provider_balance_initial_reports"
    )
    already_sent = {int(row["admin_telegram_id"]) for row in rows}
    lines = ["📊 <b>Provider Balance Report</b>", "", "Initial balance report after the provider monitoring update.", ""]
    for item in snapshots:
        if item["error"]:
            value = f'<code>{html.escape(item["balance"])}</code>'
            note = f"\n   <i>{html.escape(item['error'])}</i>"
        else:
            value = f'<code>{html.escape(item["balance"])} {html.escape(item["currency"])}</code>'
            note = ""
        lines.append(f"<b>{html.escape(item['label'])}:</b> {value}{note}")
    lines.extend(["", "<b>Low balance threshold:</b> <code>₦500 NGN</code>", "<i>Automatic checks run every 5 minutes.</i>"])
    message = "\n".join(lines)

    for admin_id in admin_ids:
        if admin_id in already_sent:
            continue
        try:
            await bot.send_message(admin_id, message, parse_mode="HTML", disable_web_page_preview=True)
            await pool().execute(
                """INSERT INTO provider_balance_initial_reports(admin_telegram_id)
                   VALUES($1) ON CONFLICT(admin_telegram_id) DO NOTHING""",
                admin_id,
            )
        except Exception:
            logger.exception("[PROVIDER_BALANCE] Initial report delivery failed for Super Admin %s", admin_id)


async def _process_low_balance_alerts(bot, snapshots: list[dict], admin_ids: list[int]) -> None:
    for item in snapshots:
        if item["error"] or item["currency"] != "NGN":
            continue
        try:
            balance = Decimal(str(item["raw_balance"]))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not balance.is_finite():
            continue

        for admin_id in admin_ids:
            state = await pool().fetchrow(
                """SELECT below_threshold FROM provider_balance_alert_state
                   WHERE provider_key=$1 AND admin_telegram_id=$2""",
                item["key"], admin_id,
            )
            was_below = bool(state["below_threshold"]) if state else False
            is_below = balance < LOW_BALANCE_THRESHOLD

            if is_below and not was_below:
                message = (
                    "⚠️ <b>Provider Low Balance Alert</b>\n\n"
                    f"<b>Provider:</b> <code>{html.escape(item['label'])}</code>\n"
                    f"<b>Current Balance:</b> <code>₦{balance:,.2f}</code>\n"
                    "<b>Alert Threshold:</b> <code>₦500</code>\n\n"
                    "<b>Status:</b> <code>Low Balance</code>\n\n"
                    "Please top up this provider to avoid service interruptions."
                )
                try:
                    await bot.send_message(admin_id, message, parse_mode="HTML")
                except Exception:
                    logger.exception(
                        "[PROVIDER_BALANCE] Low balance alert failed for %s / Super Admin %s",
                        item["key"], admin_id,
                    )
                    continue

            await pool().execute(
                """INSERT INTO provider_balance_alert_state(
                       provider_key,admin_telegram_id,below_threshold,balance_text,currency,updated_at
                   ) VALUES($1,$2,$3,$4,'NGN',NOW())
                   ON CONFLICT(provider_key,admin_telegram_id) DO UPDATE SET
                       below_threshold=EXCLUDED.below_threshold,
                       balance_text=EXCLUDED.balance_text,
                       currency=EXCLUDED.currency,
                       updated_at=NOW()""",
                item["key"], admin_id, is_below, f"{balance:.2f}",
            )


async def provider_balance_monitor_worker(bot) -> None:
    """Send one initial all-provider report, then monitor NGN balances every five minutes."""
    while True:
        try:
            admin_ids = sorted(int(value) for value in get_settings().super_admin_ids)
            snapshots = await asyncio.gather(*(
                _fetch_provider(key, label, client, error_type)
                for key, label, client, error_type in PROVIDERS
            ))
            if admin_ids:
                await _send_initial_reports(bot, snapshots, admin_ids)
                await _process_low_balance_alerts(bot, snapshots, admin_ids)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[PROVIDER_BALANCE] Monitoring cycle failed")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
