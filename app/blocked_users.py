from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from html import escape

from aiogram.exceptions import TelegramForbiddenError

from .config import get_settings
from .db import pool

logger = logging.getLogger(__name__)


class BlockedUserCleanupBot:
    """Bot proxy that permanently cleans ordinary accounts after Telegram confirms a block."""

    def __init__(self, bot):
        self._bot = bot

    def __getattr__(self, name):
        return getattr(self._bot, name)

    async def send_message(self, *args, **kwargs):
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        try:
            return await self._bot.send_message(*args, **kwargs)
        except TelegramForbiddenError as exc:
            if not _is_user_blocked_error(exc):
                raise
            if chat_id is not None:
                await cleanup_blocked_user(self._bot, int(chat_id), context="send_message")
            raise from_blocked_cleanup(exc)

    async def copy_message(self, *args, **kwargs):
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        try:
            return await self._bot.copy_message(*args, **kwargs)
        except TelegramForbiddenError as exc:
            if not _is_user_blocked_error(exc):
                raise
            if chat_id is not None:
                await cleanup_blocked_user(self._bot, int(chat_id), context="copy_message")
            raise from_blocked_cleanup(exc)


class BlockedUserDeliveryError(Exception):
    pass


def _is_user_blocked_error(exc: TelegramForbiddenError) -> bool:
    return "bot was blocked by the user" in str(exc).lower()


def from_blocked_cleanup(exc: TelegramForbiddenError) -> BlockedUserDeliveryError:
    return BlockedUserDeliveryError(str(exc))


async def _fingerprint_secret(conn) -> str:
    secret = await conn.fetchval(
        "SELECT value FROM bot_settings WHERE key='blocked_user_fingerprint_secret'"
    )
    if not secret:
        candidate = secrets.token_urlsafe(48)
        await conn.execute(
            """INSERT INTO bot_settings(key,value) VALUES('blocked_user_fingerprint_secret',$1)
               ON CONFLICT(key) DO NOTHING""",
            candidate,
        )
        secret = await conn.fetchval(
            "SELECT value FROM bot_settings WHERE key='blocked_user_fingerprint_secret'"
        )
    return str(secret)


def _fingerprint(telegram_id: int, secret: str) -> str:
    payload = f"noyra-blocked-user:{int(telegram_id)}".encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


async def is_blocked_user(telegram_id: int) -> bool:
    async with pool().acquire() as conn:
        secret = await _fingerprint_secret(conn)
        fingerprint = _fingerprint(telegram_id, secret)
        return bool(await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM blocked_user_fingerprints WHERE fingerprint=$1)",
            fingerprint,
        ))


async def cleanup_blocked_user(bot, telegram_id: int, *, context: str) -> dict:
    """Anonymize financial history, erase personal account data, and notify Super Admins."""
    telegram_id = int(telegram_id)
    account = None
    credits_removed = 0

    async with pool().acquire() as conn:
        async with conn.transaction():
            secret = await _fingerprint_secret(conn)
            fingerprint = _fingerprint(telegram_id, secret)
            account = await conn.fetchrow(
                """SELECT ua.role, ua.user_id, tp.display_name, tp.username,
                          COALESCE(ca.balance,0) AS balance,
                          COALESCE(ca.giftable_balance,0) AS giftable_balance,
                          COALESCE(dca.remaining,0) AS daily_remaining
                   FROM user_accounts ua
                   LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
                   LEFT JOIN credit_accounts ca ON ca.telegram_id=ua.telegram_id
                   LEFT JOIN daily_credit_allowances dca ON dca.telegram_id=ua.telegram_id
                   WHERE ua.telegram_id=$1
                   FOR UPDATE OF ua""",
                telegram_id,
            )
            if not account or str(account["role"]) == "super_admin":
                return {"deleted": False, "reason": "account_missing_or_protected"}

            claimed = await conn.fetchval(
                """INSERT INTO blocked_user_fingerprints(fingerprint,reason)
                   VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING fingerprint""",
                fingerprint, f"Telegram Forbidden during {context}",
            )
            if claimed is None:
                return {"deleted": False, "reason": "already_cleaned"}

            credits_removed = int(account["balance"] or 0) + int(account["daily_remaining"] or 0)

            # Keep payment and credit-ledger audit rows, but sever their account link
            # and remove descriptive metadata that could identify the deleted user.
            await conn.execute(
                """UPDATE credit_ledger SET telegram_id=NULL,
                       reference='anonymized-ledger:' || id::text,
                       description='Anonymized after account deletion', metadata='{}'::jsonb
                   WHERE telegram_id=$1""",
                telegram_id,
            )
            await conn.execute("UPDATE payment_intents SET telegram_id=NULL WHERE telegram_id=$1", telegram_id)
            await conn.execute("UPDATE payments SET telegram_id=NULL WHERE telegram_id=$1", telegram_id)

            # Remove non-FK personal/activity records and any pending credit transfers.
            await conn.execute(
                "UPDATE credit_gifts SET sender_telegram_id=NULL WHERE sender_telegram_id=$1",
                telegram_id,
            )
            await conn.execute(
                "UPDATE credit_gifts SET recipient_telegram_id=NULL WHERE recipient_telegram_id=$1",
                telegram_id,
            )
            await conn.execute(
                "DELETE FROM admin_broadcast_deliveries WHERE recipient_telegram_id=$1",
                telegram_id,
            )

            for table in (
                "telegram_profiles",
                "access_users",
                "creator_profiles",
                "reply_admins",
                "delivered_replies",
                "generation_attempts",
                "provider_usage_events",
                "referral_campaign_deliveries",
            ):
                await conn.execute(f"DELETE FROM {table} WHERE telegram_id=$1", telegram_id)

            await conn.execute("DELETE FROM user_accounts WHERE telegram_id=$1", telegram_id)

    username = str(account["username"] or "").strip()
    display_name = str(account["display_name"] or "").strip() or "Unknown"
    username_text = f"@{escape(username)}" if username else "Not available"
    notice = (
        "<b>NOYRA AI — BLOCKED USER CLEANUP</b>\n\n"
        "Telegram confirmed that this user blocked the bot.\n"
        "The ordinary user account and personal data were permanently deleted.\n"
        "Remaining credits were cleared; payment and credit audit records were anonymized and retained.\n\n"
        f"Name: <b>{escape(display_name)}</b>\n"
        f"Username: <b>{username_text}</b>\n"
        f"Telegram ID: <code>{telegram_id}</code>\n"
        f"Credits cleared: <b>{credits_removed:,}</b>\n"
        f"Trigger: <code>{escape(context)}</code>"
    )
    for admin_id in sorted(get_settings().super_admin_ids):
        try:
            await bot.send_message(admin_id, notice, parse_mode="HTML")
        except Exception:
            logger.exception("[BLOCKED USER] Could not notify Super Admin %s", admin_id)

    logger.warning(
        "[BLOCKED USER] Account deleted and personal data erased telegram_id=%s username=%s context=%s",
        telegram_id, username or "none", context,
    )
    return {"deleted": True, "telegram_id": telegram_id, "username": username}



async def cleanup_historical_blocked_users(bot) -> int:
    """Clean accounts whose earlier referral deliveries already recorded an explicit block error."""
    rows = await pool().fetch(
        """SELECT DISTINCT telegram_id
           FROM referral_campaign_deliveries
           WHERE status='failed'
             AND error ILIKE '%bot was blocked by the user%'
           ORDER BY telegram_id"""
    )
    cleaned = 0
    for row in rows:
        telegram_id = int(row["telegram_id"])
        if await is_blocked_user(telegram_id):
            continue
        result = await cleanup_blocked_user(
            bot, telegram_id, context="historical_referral_campaign_failure"
        )
        if result.get("deleted"):
            cleaned += 1
    if cleaned:
        logger.warning("[BLOCKED USER] Historical cleanup completed: deleted=%s", cleaned)
    return cleaned
