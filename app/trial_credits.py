from __future__ import annotations

import asyncio
import json
import logging

from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .config import get_settings
from .db import pool

logger = logging.getLogger(__name__)


def _expiry_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
    ]])


def _expiry_message(amount: int) -> str:
    return (
        "<b>Unused Trial Credits Expired!</b>\\n\\n"
        f"Your <b>{amount:,} Trial credits</b> have expired.\\n\\n"
        "Your purchased credits remain safe and available."
    )


async def expire_legacy_signup_trials(bot) -> dict[str, int]:
    """Expire only unused legacy launch-signup credits once; preserve all permanent credits."""
    affected: list[tuple[int, int]] = []
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(7319042026)")
            done = await conn.fetchval(
                "SELECT value FROM bot_settings WHERE key='signup_trial_legacy_expiry_v1'"
            )
            if done == "done":
                return {"users": 0, "credits": 0}

            rows = await conn.fetch(
                """SELECT id,telegram_id,amount,entry_type,reference,metadata,created_at
                   FROM credit_ledger
                   WHERE telegram_id IS NOT NULL
                   ORDER BY telegram_id,created_at,id"""
            )
            state: dict[int, dict[str, int]] = {}
            for row in rows:
                uid = int(row["telegram_id"])
                item = state.setdefault(uid, {"trial": 0, "permanent": 0})
                amount = int(row["amount"])
                ref = str(row["reference"] or "")
                entry = str(row["entry_type"] or "")
                metadata = row["metadata"] or {}
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except Exception:
                        metadata = {}
                metadata = metadata if isinstance(metadata, dict) else {}

                if entry == "credit" and amount > 0:
                    if ref.startswith("launch-signup:"):
                        item["trial"] += amount
                    else:
                        item["permanent"] += amount
                elif entry == "debit" and amount < 0:
                    source = str(metadata.get("source") or "")
                    if source in {"admin_adjustment", "admin_transferability_adjustment"} or ref.startswith("admin-credit-deduct:"):
                        item["permanent"] = max(0, item["permanent"] + amount)
                        continue
                    daily_used = int(metadata.get("daily_credits_used") or 0)
                    wallet_used = metadata.get("purchased_credits_used")
                    if wallet_used is None:
                        wallet_used = max(0, -amount - daily_used)
                    remaining = max(0, int(wallet_used))
                    from_trial = min(item["trial"], remaining)
                    item["trial"] -= from_trial
                    remaining -= from_trial
                    item["permanent"] = max(0, item["permanent"] - remaining)

            for uid, item in state.items():
                trial_left = max(0, int(item["trial"]))
                if not trial_left:
                    continue
                current = await conn.fetchval(
                    "SELECT balance FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE",
                    uid,
                )
                removable = min(trial_left, max(0, int(current or 0)))
                if not removable:
                    continue
                await conn.execute(
                    "UPDATE credit_accounts SET balance=balance-$2,updated_at=NOW() WHERE telegram_id=$1",
                    uid, removable,
                )
                await conn.execute(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'debit',$3,'Expired unused legacy signup trial credits',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING""",
                    uid, -removable, f"trial-expiry:legacy:{uid}",
                    json.dumps({"source": "signup_trial_expiry", "expired_credits": removable}),
                )
                affected.append((uid, removable))

            await conn.execute(
                """INSERT INTO bot_settings(key,value,updated_at)
                   VALUES('signup_trial_legacy_expiry_v1','done',NOW())
                   ON CONFLICT(key) DO UPDATE SET value='done',updated_at=NOW()"""
            )

    total = sum(amount for _, amount in affected)
    for uid, amount in affected:
        try:
            await bot.send_message(uid, _expiry_message(amount), parse_mode=ParseMode.HTML, reply_markup=_expiry_keyboard())
        except Exception:
            logger.info("[TRIAL] Could not notify user %s about legacy expiry", uid, exc_info=True)

    if affected:
        summary = (
            "<b>Legacy signup trial expiry completed</b>\n\n"
            f"Users affected: <b>{len(affected):,}</b>\n"
            f"Trial credits expired: <b>{total:,}</b>\n"
            "Purchased credits, referral earnings and admin gifts were preserved."
        )
        for admin_id in get_settings().super_admin_ids:
            try:
                await bot.send_message(int(admin_id), summary, parse_mode=ParseMode.HTML)
            except Exception:
                logger.warning("[TRIAL] Could not notify Super Admin %s", admin_id, exc_info=True)
    logger.info("[TRIAL] Legacy signup trial expiry completed users=%s credits=%s", len(affected), total)
    return {"users": len(affected), "credits": total}




async def expire_legacy_referral_admin_gifts(bot) -> dict[str, int]:
    """Keep legacy referral rewards and admin gifts permanent; never expire them."""
    # Referral rewards and Admin Gift credits are permanent. This startup hook
    # remains for compatibility, but intentionally performs no balance or
    # ledger mutations and sends no expiry notification.
    logger.info("[TRIAL] Legacy referral/admin-gift expiry skipped: both credit types are permanent")
    return {
        "users": 0,
        "credits": 0,
        "referral_credits": 0,
        "admin_gift_credits": 0,
        "skipped": 0,
    }


async def expire_due_signup_trials(bot) -> int:
    expired: list[tuple[int, int]] = []
    async with pool().acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """SELECT telegram_id,balance FROM trial_credit_accounts
                   WHERE balance>0 AND expires_at<=NOW()
                   ORDER BY expires_at LIMIT 100
                   FOR UPDATE SKIP LOCKED"""
            )
            for row in rows:
                uid = int(row["telegram_id"])
                amount = int(row["balance"])
                if amount <= 0:
                    continue
                await conn.execute(
                    "UPDATE trial_credit_accounts SET balance=0,updated_at=NOW() WHERE telegram_id=$1",
                    uid,
                )
                await conn.execute(
                    """INSERT INTO credit_ledger(telegram_id,amount,entry_type,reference,description,metadata)
                       VALUES($1,$2,'debit',$3,'Expired unused signup trial credits',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING""",
                    uid, -amount, f"trial-expiry:signup:{uid}",
                    json.dumps({"source": "signup_trial_expiry", "expired_credits": amount}),
                )
                expired.append((uid, amount))

    for uid, amount in expired:
        message = _expiry_message(amount)
        try:
            await bot.send_message(uid, message, parse_mode=ParseMode.HTML, reply_markup=_expiry_keyboard())
        except Exception:
            logger.info("[TRIAL] Could not notify user %s about trial expiry", uid, exc_info=True)
        for admin_id in get_settings().super_admin_ids:
            try:
                await bot.send_message(
                    int(admin_id),
                    f"<b>Signup trial expired</b>\nUser: <code>{uid}</code>\nCredits: <b>{amount:,}</b>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.warning("[TRIAL] Could not notify Super Admin %s", admin_id, exc_info=True)
    return len(expired)


async def trial_expiry_worker(bot) -> None:
    while True:
        try:
            await expire_due_signup_trials(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[TRIAL] Expiry worker failed")
        await asyncio.sleep(300)
