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
        InlineKeyboardButton(text="Subscribe", callback_data="subscribe:open"),
        InlineKeyboardButton(text="Purchase Credits", callback_data="credits:open"),
    ]])


def _expiry_message(amount: int) -> str:
    return (
        f"Your trial ({amount:,}) Noyra AI credits expired. "
        "To continue using Noyra AI for your reply assist buy credits or subscribe for a plan."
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




def _legacy_bonus_message(amount: int) -> str:
    return (
        f"Your ({amount:,}) Noyra AI legacy referral/admin gift credits expired. "
        "To continue using Noyra AI for your reply assist buy credits or subscribe for a plan."
    )


async def expire_legacy_referral_admin_gifts(bot) -> dict[str, int]:
    """One-time cleanup of unused legacy referral rewards and admin gifts.

    Historical admin gifts were included in giftable_balance by an old startup
    migration. Reconstruct both wallet pools from the ledger and only proceed
    when they exactly match the live account, so paid credits are never removed.
    """
    affected: list[tuple[int, int, int, int]] = []
    skipped = 0

    def metadata_dict(value) -> dict:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                value = {}
        return value if isinstance(value, dict) else {}

    def consume(lots: list[dict], amount: int) -> int:
        remaining = max(0, int(amount))
        for lot in lots:
            if remaining <= 0:
                break
            take = min(int(lot["remaining"]), remaining)
            lot["remaining"] -= take
            remaining -= take
        return remaining

    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(7319042027)")
            done = await conn.fetchval(
                "SELECT value FROM bot_settings WHERE key='legacy_referral_admin_gift_expiry_v1'"
            )
            if done == "done":
                return {"users": 0, "credits": 0, "referral_credits": 0,
                        "admin_gift_credits": 0, "skipped": 0}

            rows = await conn.fetch(
                """SELECT id,telegram_id,amount,entry_type,reference,metadata,created_at
                   FROM credit_ledger
                   WHERE telegram_id IS NOT NULL
                   ORDER BY telegram_id,created_at,id"""
            )
            state: dict[int, dict] = {}
            for row in rows:
                uid = int(row["telegram_id"])
                item = state.setdefault(uid, {
                    "giftable": [], "nontransferable": [], "errors": [],
                })
                amount = int(row["amount"])
                reference = str(row["reference"] or "")
                entry = str(row["entry_type"] or "")
                metadata = metadata_dict(row["metadata"])
                source = str(metadata.get("source") or "")

                if entry == "credit" and amount > 0:
                    if source == "admin_gift" or reference.startswith("admin-gift:"):
                        # Legacy migration treated these old gifts as giftable.
                        item["giftable"].append({
                            "kind": "admin_gift", "remaining": amount,
                        })
                    elif (
                        reference.startswith("payment:")
                        or source == "admin_purchase"
                        or reference.startswith("gift-claim:")
                        or reference.startswith("gift-reverse:")
                    ):
                        item["giftable"].append({
                            "kind": "paid_or_transferred", "remaining": amount,
                        })
                    elif reference.startswith("referral-") or reference.startswith("campaign-referral"):
                        item["nontransferable"].append({
                            "kind": "referral", "remaining": amount,
                        })
                    elif reference.startswith("launch-signup:"):
                        item["nontransferable"].append({
                            "kind": "legacy_signup_trial", "remaining": amount,
                        })
                    else:
                        item["nontransferable"].append({
                            "kind": "other", "remaining": amount,
                        })
                    continue

                if entry != "debit" or amount >= 0:
                    continue

                if source == "admin_transferability_adjustment":
                    # Lock/unlock entries alter giftability only, not wallet balance.
                    continue

                if source == "signup_trial_expiry":
                    if reference.startswith("trial-expiry:signup:"):
                        # New signup trials live in trial_credit_accounts, not this wallet.
                        continue
                    if reference.startswith("trial-expiry:legacy:"):
                        leftover = consume(
                            [lot for lot in item["nontransferable"]
                             if lot["kind"] == "legacy_signup_trial"],
                            -amount,
                        )
                        if leftover:
                            item["errors"].append("legacy signup expiry cannot be reconciled")
                        continue

                if source == "legacy_bonus_expiry":
                    gift_used = max(0, int(metadata.get("expired_admin_gift_credits") or 0))
                    referral_used = max(0, int(metadata.get("expired_referral_credits") or 0))
                    if consume(
                        [lot for lot in item["giftable"] if lot["kind"] == "admin_gift"],
                        gift_used,
                    ) or consume(
                        [lot for lot in item["nontransferable"] if lot["kind"] == "referral"],
                        referral_used,
                    ):
                        item["errors"].append("prior bonus expiry cannot be reconciled")
                    continue

                if source == "admin_adjustment":
                    giftable_used = max(0, int(metadata.get("giftable_credits_removed") or 0))
                    nontransferable_used = max(0, -amount - giftable_used)
                else:
                    if "purchased_credits_used" in metadata:
                        wallet_used = max(0, int(metadata.get("purchased_credits_used") or 0))
                    elif "daily_credits_used" in metadata or "trial_credits_used" in metadata:
                        wallet_used = max(
                            0,
                            -amount
                            - int(metadata.get("daily_credits_used") or 0)
                            - int(metadata.get("trial_credits_used") or 0),
                        )
                    else:
                        item["errors"].append("unclassified wallet debit")
                        continue

                    # Match the historical giftable-balance migration's fallback.
                    if "giftable_credits_used" in metadata:
                        giftable_used = max(0, int(metadata.get("giftable_credits_used") or 0))
                    elif "purchased_credits_used" in metadata:
                        giftable_used = wallet_used
                    else:
                        giftable_used = 0
                    if giftable_used > wallet_used:
                        item["errors"].append("giftable debit exceeds wallet debit")
                        continue
                    nontransferable_used = wallet_used - giftable_used

                if consume(item["giftable"], giftable_used):
                    item["errors"].append("giftable wallet debit exceeds ledger credits")
                if consume(item["nontransferable"], nontransferable_used):
                    item["errors"].append("non-transferable wallet debit exceeds ledger credits")

            for uid, item in state.items():
                target_gift = sum(
                    int(lot["remaining"]) for lot in item["giftable"]
                    if lot["kind"] == "admin_gift"
                )
                target_referral = sum(
                    int(lot["remaining"]) for lot in item["nontransferable"]
                    if lot["kind"] == "referral"
                )
                total = target_gift + target_referral
                if total <= 0:
                    continue

                reference = f"bonus-expiry:legacy:{uid}"
                already_done = await conn.fetchval(
                    "SELECT 1 FROM credit_ledger WHERE reference=$1",
                    reference,
                )
                if already_done:
                    continue

                account = await conn.fetchrow(
                    """SELECT balance,giftable_balance
                       FROM credit_accounts WHERE telegram_id=$1 FOR UPDATE""",
                    uid,
                )
                if not account or item["errors"]:
                    skipped += 1
                    continue

                balance = int(account["balance"] or 0)
                giftable_balance = int(account["giftable_balance"] or 0)
                nontransferable_balance = balance - giftable_balance
                reconstructed_giftable = sum(int(x["remaining"]) for x in item["giftable"])
                reconstructed_nontransferable = sum(
                    int(x["remaining"]) for x in item["nontransferable"]
                )
                if (
                    balance < 0
                    or giftable_balance < 0
                    or nontransferable_balance < 0
                    or reconstructed_giftable != giftable_balance
                    or reconstructed_nontransferable != nontransferable_balance
                    or target_gift > giftable_balance
                    or target_referral > nontransferable_balance
                ):
                    skipped += 1
                    continue

                new_balance = balance - total
                new_giftable = giftable_balance - target_gift
                await conn.execute(
                    """UPDATE credit_accounts
                       SET balance=$2,giftable_balance=$3,updated_at=NOW()
                       WHERE telegram_id=$1""",
                    uid, new_balance, new_giftable,
                )
                await conn.execute(
                    """INSERT INTO credit_ledger(
                           telegram_id,amount,entry_type,reference,description,metadata
                       ) VALUES($1,$2,'debit',$3,
                                'Expired unused legacy referral and admin-gift credits',$4::jsonb)
                       ON CONFLICT(reference) DO NOTHING""",
                    uid, -total, reference,
                    json.dumps({
                        "source": "legacy_bonus_expiry",
                        "expired_admin_gift_credits": target_gift,
                        "expired_referral_credits": target_referral,
                        "expired_credits": total,
                    }),
                )
                affected.append((uid, total, target_referral, target_gift))

            if skipped == 0:
                await conn.execute(
                    """INSERT INTO bot_settings(key,value,updated_at)
                       VALUES('legacy_referral_admin_gift_expiry_v1','done',NOW())
                       ON CONFLICT(key) DO UPDATE SET value='done',updated_at=NOW()"""
                )

    total = sum(amount for _, amount, _, _ in affected)
    referral_total = sum(amount for _, _, amount, _ in affected)
    admin_gift_total = sum(amount for _, _, _, amount in affected)

    for uid, amount, _, _ in affected:
        try:
            await bot.send_message(
                uid,
                _legacy_bonus_message(amount),
                parse_mode=ParseMode.HTML,
                reply_markup=_expiry_keyboard(),
            )
        except Exception:
            logger.info(
                "[TRIAL] Could not notify user %s about legacy bonus expiry",
                uid,
                exc_info=True,
            )

    if affected or skipped:
        summary = (
            "<b>Legacy referral/admin-gift expiry</b>\n\n"
            f"Users notified: <b>{len(affected):,}</b>\n"
            f"Total credits expired: <b>{total:,}</b>\n"
            f"Referral credits: <b>{referral_total:,}</b>\n"
            f"Admin-gift credits: <b>{admin_gift_total:,}</b>\n"
            f"Accounts skipped for balance-safety checks: <b>{skipped:,}</b>"
        )
        for admin_id in get_settings().super_admin_ids:
            try:
                await bot.send_message(int(admin_id), summary, parse_mode=ParseMode.HTML)
            except Exception:
                logger.warning(
                    "[TRIAL] Could not notify Super Admin %s about legacy bonus expiry",
                    admin_id,
                    exc_info=True,
                )

    logger.info(
        "[TRIAL] Legacy referral/admin-gift expiry users=%s credits=%s skipped=%s",
        len(affected), total, skipped,
    )
    return {
        "users": len(affected),
        "credits": total,
        "referral_credits": referral_total,
        "admin_gift_credits": admin_gift_total,
        "skipped": skipped,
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
        await asyncio.sleep(60)
