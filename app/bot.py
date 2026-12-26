from __future__ import annotations



import asyncio
import base64

import html
from html.parser import HTMLParser
import io
import json

import logging
import re
import random
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from dataclasses import dataclass



from aiogram import BaseMiddleware, Dispatcher, F, Router

from aiogram.enums import ChatType, ParseMode

from aiogram.filters import Command, CommandObject, CommandStart

from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message



from .config import get_settings
from .maintenance import maintenance_blocks_generation
from .telegram_formatting import normalize_telegram_newlines
from .db import pool
from .credit_pricing import is_credit_purchase_whitelisted, x_service_credits_per_unit, x_service_rate, x_service_total_credits, x_views_credits_per_1000
from .credit_pools import calculate_purchase_bonus
from .feature_vote import router as feature_vote_router

from . import repository
from . import raid_reader

from .resolver import (

    ResolvedTweet,

    resolve_input,

    resolve_tweet_links,

)

from .generator import (

    GeneratedReply,

    generate_reply,

    generate_replies_batch,

)

from .twitter import extract_tweet_links, parse_tweet_url, SocialDataProvider, TwitterAPIsProvider
from .style import creator_style
from .filter_words import parse_filter_words
from .payments import PaymentError, payment_service
from .gas import GasError, gas_naira_per_usd, gas_service, naira_to_usd, normalize_usd, format_native_amount
from .gas_receipts import get_or_create_receipt_token
from .gas_pricing import GasPricingError, calculate_gas_quote, gas_price_service
from .gas_networks import GasNetworkError, NativeTransferEstimate, native_gas_adapter, supported_native_assets, evm_native_gas_adapter
from .gas_evm_diagnostics import run_evm_readonly_diagnostics
from .gas_wallets import GasWalletValidationError, validate_non_evm_wallet, validate_near_destination
from .gas_non_evm import probe_non_evm_network
from . import gas_readiness
from .volboo import VolbooError, volboo_service
from .paystack import PaystackError, paystack_service
from .owlet import OwletError, owlet_client, format_rate
from .the_owlet import TheOwletError, the_owlet_client
from . import bookmarks as x_bookmarks
from . import likes as x_likes
from . import x_comments
from . import repost as x_repost
from .rss import RssError, rss_client
from .x_views_delivery import _slow_drip_batch_interval_seconds, _slow_drip_batch_plan, _notify_failed_order
from . import secure_config
from .oaaketh.runtime import oaaketh_runtime

from .notifications import send_comeback_broadcast, send_generation_resumed_broadcast, send_maintenance_broadcast, send_x_views_bonus_notice
from . import referral_campaigns
from . import subscriptions, x_identity
from .raid_reader import (
    ReaderPasswordRequired, begin_reader_login, finish_reader_login,
    cancel_reader_login, reader_credentials_ready,
    begin_reader_qr_login, wait_reader_qr_login, finish_reader_qr_login,
    cancel_reader_qr_login,
    reserve_poi_image, mark_poi_image_used, release_poi_image,
    RAID_READER_MESSAGE_PREFIX,
)
from .blocked_users import (
    BlockedUserCleanupBot,
    is_blocked_user,
    request_blocked_user_recovery,
    review_blocked_user_recovery,
)





PROVIDER_PAUSE_USER_NOTICE = (
    "Noyra AI has temporarily paused reply generation due to a service issue.\n\n"
    "Our team has been notified and is working to restore service.\n\n"
    "Thank you for using Noyra AI."
)

MAINTENANCE_USER_NOTICE = (
    "Noyra AI is currently under maintenance.\n\n"
    "Reply generation is temporarily unavailable. Your submitted links will remain untouched."
)


def _maintenance_navigation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open"),
    ]])

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _typing_action(bot, chat_id: int):
    """Keep Telegram's native typing indicator visible during reply generation."""
    stopped = asyncio.Event()

    async def refresh_typing() -> None:
        while not stopped.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action="typing")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("[TELEGRAM] Could not refresh typing indicator", exc_info=True)
            try:
                await asyncio.wait_for(stopped.wait(), timeout=4)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(refresh_typing(), name=f"noyra-typing-{chat_id}")
    try:
        yield
    finally:
        stopped.set()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _notify_super_admin_new_order(
    bot, *, username: str | None, service: str, order_id: str,
    post_url: str, quantity: int, unit: str, credits: int, status: str = "Processing",
) -> None:
    """Send a best-effort new-order alert to every configured Super Admin."""
    admin_ids = sorted(get_settings().super_admin_ids)
    if not admin_ids:
        return
    username_label = html.escape(f"@{username.lstrip('@')}" if username else "Not set")
    safe_url = html.escape(str(post_url or ""), quote=True)
    short_id = html.escape(str(order_id)[:8].upper())
    message = (
        "🛒 <b>New Order Received</b>\n\n"
        f"<b>User:</b> <code>{username_label}</code>\n"
        f"<b>Service:</b> <code>{html.escape(service)}</code>\n"
        f"<b>Order ID:</b> <code>{short_id}</code>\n\n"
        f"<b>Post:</b> <a href=\"{safe_url}\">Open 𝕏 post</a>\n"
        f"<b>Quantity:</b> <code>{int(quantity):,} {html.escape(unit)}</code>\n"
        f"<b>Credits Used:</b> <code>💳 {int(credits):,} credits</code>\n\n"
        f"<b>Status:</b> <code>{html.escape(status)}</code>"
    )
    for admin_id in admin_ids:
        try:
            await bot.send_message(
                int(admin_id), message, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("[ORDER_ALERT] Could not notify Super Admin %s for order %s", admin_id, short_id)


router = Router()


@router.message(Command("walletkeyaudit"))
async def one_time_wallet_key_audit(message: Message) -> None:
    """Super Admin-only, private-chat, one-time wallet audit and encrypted-key backup."""
    if not message.from_user:
        return
    telegram_id = int(message.from_user.id)
    if telegram_id not in get_settings().super_admin_ids:
        await message.answer("Super Admin access is required.")
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Run this command in the Noyra bot's private chat.")
        return

    # A completed audit is intentionally silent forever after its first successful run.
    already_completed = await pool().fetchval(
        "SELECT completed_at IS NOT NULL FROM wallet_key_audit_once WHERE id=TRUE"
    )
    if already_completed:
        return

    try:
        audit = await payment_service.audit_wallet_encryption()
        sweep_audit = await payment_service.audit_sweep_receipts()
        full_report = {"wallets": audit, "sweeps": sweep_audit}
        key_row = await pool().fetchrow(
            """SELECT encrypted_value,encryption_version,updated_at
               FROM noyra_runtime_config WHERE setting_key='WALLET_ENCRYPTION_KEY'"""
        )
        if not key_row or not str(key_row["encrypted_value"] or "").strip():
            raise PaymentError("The encrypted wallet-key backup record is missing.")

        sections = []
        for label, key in (("Legacy wallets", "legacy_wallets"),
                           ("Generated wallets", "generated_wallets")):
            data = audit[key]
            sections.append(
                f"{label}: {data['total']} total · "
                f"{data['current_key_verified']} current-key verified · "
                f"{data['previous_key_only']} previous-key only · "
                f"{data['undecryptable']} undecryptable · "
                f"{data['address_mismatch']} address mismatch"
            )
        summary = (
            "<b>One-Time Wallet Encryption Audit</b>\n\n"
            f"Current key fingerprint: <code>{html.escape(audit['key_fingerprint'])}</code>\n"
            + "\n".join(html.escape(line) for line in sections)
            + "\n"
            + html.escape(
                f"Sweep receipts: {sweep_audit['total']} total · "
                f"{sweep_audit['verified']} verified · "
                f"{sweep_audit['failed_receipt']} failed · "
                f"{sweep_audit['missing_matching_transfer']} missing transfer · "
                f"{sweep_audit['rpc_unavailable_or_unreadable']} RPC unavailable · "
                f"{sweep_audit['missing_sweep_hash']} missing hash · "
                f"{sweep_audit['treasury_unconfigured']} treasury not configured"
            )
            + "\n\nNo wallet records were changed. No transaction was signed or broadcast. "
              "No funds were moved.\n\n"
              "This checker will now be permanently locked after the backup files are delivered."
        )

        audit_file = {
            "report": full_report,
            "note": "Read-only wallet and sweep audit. No private keys are included.",
        }
        backup_file = {
            "format": "noyra-encrypted-runtime-setting-backup-v1",
            "setting_key": "WALLET_ENCRYPTION_KEY",
            "encryption_version": int(key_row["encryption_version"]),
            "updated_at": str(key_row["updated_at"]),
            "key_fingerprint_sha256": audit["key_fingerprint"],
            "encrypted_value": str(key_row["encrypted_value"]),
            "important": (
                "This is encrypted database ciphertext, not the plaintext wallet key. "
                "Restoration also requires the exact NOYRA_MASTER_KEY. Back up that master "
                "key separately in a secure offline location. Never store both together."
            ),
        }

        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(781204613)")
                marker = await conn.fetchrow(
                    "SELECT completed_at FROM wallet_key_audit_once WHERE id=TRUE FOR UPDATE"
                )
                if marker and marker["completed_at"] is not None:
                    return

                await message.answer(summary, parse_mode=ParseMode.HTML)
                await message.answer_document(
                    BufferedInputFile(
                        json.dumps(audit_file, indent=2, ensure_ascii=False).encode("utf-8"),
                        filename="noyra-wallet-audit-report.json",
                    ),
                    caption="Full wallet-by-wallet verification report. No private keys included.",
                )
                await message.answer_document(
                    BufferedInputFile(
                        json.dumps(backup_file, indent=2, ensure_ascii=False).encode("utf-8"),
                        filename="noyra-encrypted-wallet-key-backup.json",
                    ),
                    caption=(
                        "Encrypted wallet-key backup. Keep it private. "
                        "It cannot be decrypted without your exact NOYRA_MASTER_KEY."
                    ),
                )
                await conn.execute(
                    """UPDATE wallet_key_audit_once
                       SET completed_at=NOW(),executed_by=$1,result=$2::jsonb
                       WHERE id=TRUE AND completed_at IS NULL""",
                    telegram_id, json.dumps(full_report, ensure_ascii=False),
                )
    except Exception:
        logger.exception("One-time wallet encryption audit failed for Super Admin %s", telegram_id)
        await message.answer(
            "The wallet audit or encrypted backup delivery could not be completed. "
            "The one-time command remains available; no wallet or key was changed."
        )



# Simple multi-step prompts are snapshotted after every Telegram update.
# Objects holding live Telethon clients/tasks and payment secrets are excluded.
_DURABLE_WORKFLOW_DICTS = (
    "_pending_admin_actions",
    "_pending_credit_gifts",
    "_pending_user_gifts",
    "_pending_broadcasts",
    "_pending_support_replies",
    "_pending_support_open",
    "_pending_support_closes",
    "_pending_credit_purchase_messages",
    "_pending_gas_deposit_messages",
    "_pending_gas_purchase_inputs",
    "_pending_payment_method_action",
    "_pending_feedback_drafts",
    "_pending_feedback_messages",
    # These prompt states were previously process-local, so an update could
    # restore an empty workflow snapshot and lose the user's next typed value.
    "_pending_payment_method_add",
    "_pending_reader_logins",
)
_DURABLE_WORKFLOW_SETS = (
    "_pending_persona_prompts",
    "_pending_persona_filters",
    "_pending_support_tickets",
    "_pending_credit_purchases",
    "_pending_gas_deposits",
    "_pending_referral_campaign_time",
    "_pending_referral_campaign_milestone",
    "_pending_feedback",
)
_workflow_locks: dict[int, asyncio.Lock] = {}
# Restore persisted prompts only once per user per running process. Re-reading
# Neon before every update can overwrite a newly-created prompt with an older
# snapshot if a callback/message checkpoint is delayed or races.
_workflow_restored_users: set[int] = set()
_workflow_last_saved_payload: dict[int, str] = {}


def _workflow_lock(telegram_id: int) -> asyncio.Lock:
    return _workflow_locks.setdefault(int(telegram_id), asyncio.Lock())


def _decode_workflow_payload(raw) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _decode_workflow_session_state(raw):
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None
    return raw


async def _restore_user_workflow_state(telegram_id: int) -> None:
    """Durable workflow restoration is disabled; prompts are process-local."""
    return


async def _restore_pending_admin_action(telegram_id: int) -> str | None:
    """Use only the in-memory prompt; never read a saved session from Postgres."""
    action = _pending_admin_actions.get(int(telegram_id))
    return str(action) if action else None


async def _save_admin_user_search_session(telegram_id: int, action: str, prompt_message_id: int | None = None) -> None:
    """Admin search prompts are process-local while durable sessions are disabled."""
    return


async def _clear_admin_user_search_session(telegram_id: int) -> None:
    """No persisted admin search session exists while session saving is disabled."""
    return


def _workflow_snapshot_json(telegram_id: int) -> str:
    """Return a deterministic snapshot of this user's durable prompt state."""
    payload = {}
    for name in _DURABLE_WORKFLOW_DICTS:
        value = globals()[name].get(int(telegram_id))
        if value is not None and value != {} and value != []:
            payload[name] = value
    for name in _DURABLE_WORKFLOW_SETS:
        if int(telegram_id) in globals()[name]:
            payload[name] = True
    return json.dumps(payload, default=str, sort_keys=True)


async def _save_user_workflow_state(telegram_id: int) -> None:
    """Durable workflow checkpointing is intentionally disabled."""
    return


def _has_active_durable_workflow(telegram_id: int) -> bool:
    """Return whether this user currently has any durable prompt awaiting input."""
    return _workflow_snapshot_json(int(telegram_id)) != "{}"


_WORKFLOW_CALLBACK_EXACT = {
    "user_persona:filters", "user_persona:filters_cancel", "user_persona:filters_clear",
    "user_persona:prompt", "feedback:drop", "feedback:send", "feedback:skip",
    "feedback:cancel", "credits:custom", "credits:purchase_cancel",
    "reply_admin:gas_wallet_key", "reply_admin:gas_ton_wallet_key",
    "reply_admin:gas_ton_api_key", "reply_admin:gas_solana_wallet_key",
    "reply_admin:paystack_setup", "revenue:buyer_search", "gas:deposit",
    "gas:cancel_input", "gas:buy", "gas:amount_custom", "gas:buy_back",
    "gas:buy_cancel", "gas:asset_search", "gas:asset_picker",
    "user_support:start", "user_support:cancel", "reply_admin:users",
    "reply_admin:user_search", "reply_admin:suspend_search",
    "reply_admin:adj_nt", "reply_admin:adj_dd", "reply_admin:broadcast",
    "reply_admin:broadcast_confirm", "reply_admin:broadcast_cancel",
    "reply_admin:gift_cancel", "reply_admin:beta_limit",
    "reply_admin:manage_admins", "reply_admin:add_admin",
    "reply_admin:remove_admin", "reply_admin:home", "smm:key_set",
    "theowlet:key_set", "rss:key_set", "raid_reader:source_add",
    "raid_reader:source_topics", "raid_reader:source_remove",
    "raid_reader:self_phone", "raid_reader:self_qr", "raid_reader:cancel",
    "reply_admin:receipt_logo", "reply_admin:oaaketh_token", "reply_admin:rates",
}
_WORKFLOW_CALLBACK_PREFIXES = (
    "xviews_admin:", "credit_whitelist:", "refcampaign:",
    "reply_admin:gas_multichain_key:", "gasr:cfg:", "gasr:val:",
    "reply_admin:gas_non_evm_key:", "reply_admin:payment_method_action:",
    "gas:amount:", "gas:amount_preset:", "gas:asset:",
    "support:page:", "support:view:", "support:open_prompt:",
    "support:reply:", "support:close:", "reply_admin:adj_user:",
    "reply_admin:adj_dd_pool:", "reply_admin:credit_mode:",
    "reply_admin:gift_user:", "reply_admin:gift_confirm:",
    "reply_admin:broadcast_delete_confirm:", "reply_admin:rate_edit:", "raid_reader:assign:",
    "reply_admin:api_key:", "xprovider:",
)


def _callback_changes_durable_workflow(event: CallbackQuery) -> bool:
    callback_data = str(event.data or "")
    return (
        callback_data in _WORKFLOW_CALLBACK_EXACT
        or callback_data.startswith(_WORKFLOW_CALLBACK_PREFIXES)
    )


def _message_is_workflow_input(event: Message) -> bool:
    """Commands navigate independently; /cancel is serialized with prompt input."""
    text = str(event.text or event.caption or "").strip()
    if text.startswith("/"):
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        return command == "/cancel"
    return True


class PersistentUserWorkflowMiddleware(BaseMiddleware):
    """Compatibility no-op: Telegram updates run without workflow DB sessions."""

    async def __call__(self, handler, event, data: dict):
        return await handler(event, data)


_active_button_callbacks: set[tuple[int, int]] = set()


class CallbackAcknowledgementMiddleware(BaseMiddleware):
    """Highlight the tapped button before routing, without duplicate handler execution."""

    async def __call__(self, handler, event: CallbackQuery, data: dict):
        original_answer = event.answer
        answered = False

        async def answer_once(*args, **kwargs):
            nonlocal answered
            if answered:
                return True
            answered = True
            return await original_answer(*args, **kwargs)

        try:
            object.__setattr__(event, "answer", answer_once)
        except Exception:
            logger.exception("Could not install idempotent callback acknowledgement")
            return await handler(event, data)

        message = event.message
        markup = getattr(message, "reply_markup", None) if message else None
        callback_data = str(event.data or "")
        selected = bool(
            markup and callback_data and message
            and any(
                button.callback_data == callback_data
                for row in markup.inline_keyboard
                for button in row
            )
        )
        lock_key = None
        if selected:
            lock_key = (int(message.chat.id), int(message.message_id))
            # Ignore a second tap while this message is already navigating.
            # This prevents two callbacks from editing the same screen at once.
            if lock_key in _active_button_callbacks:
                try:
                    await answer_once("Please wait...")
                except Exception:
                    logger.debug("Could not acknowledge repeated button tap", exc_info=True)
                return None
            _active_button_callbacks.add(lock_key)

        try:
            if selected:
                try:
                    rows = []
                    for row in markup.inline_keyboard:
                        updated_row = []
                        for button in row:
                            if button.callback_data == callback_data:
                                updated_row.append(button.model_copy(update={"style": "primary"}))
                            elif button.callback_data:
                                updated_row.append(button.model_copy(update={"style": button.style or "success"}))
                            else:
                                updated_row.append(button)
                        rows.append(updated_row)

                    updated_markup = markup.model_copy(update={"inline_keyboard": rows})
                    # This markup-only edit must finish before navigation starts.
                    await message.edit_reply_markup(reply_markup=updated_markup)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A failed visual update must never prevent the original action.
                    logger.debug("Could not update selected inline button style", exc_info=True)

            task = asyncio.create_task(handler(event, data))
            done, _ = await asyncio.wait({task}, timeout=0.75)
            if task in done:
                try:
                    result = await task
                except BaseException:
                    if not answered:
                        try:
                            await answer_once()
                        except Exception:
                            logger.debug("Could not acknowledge failed callback", exc_info=True)
                    raise
                if not answered:
                    try:
                        await answer_once()
                    except Exception:
                        logger.debug("Could not acknowledge completed callback", exc_info=True)
                return result

            if not answered:
                try:
                    await answer_once()
                except Exception:
                    logger.debug("Could not acknowledge callback promptly", exc_info=True)
            return await task
        finally:
            if lock_key is not None:
                _active_button_callbacks.discard(lock_key)


# Keep well below Telegram's 4096-character message ceiling so HTML

# entity markup never pushes a result chunk over the limit.

RESULT_CHUNK_LIMIT = 3600



# Update the same progress message roughly once per second.

PROGRESS_INTERVAL_SECONDS = 1.0



# Keep large community batches stable instead of flooding the model provider.

GENERATION_CONCURRENCY = 8



# Telegram may split a huge pasted/forwarded link list into multiple messages.

# Collect consecutive link messages briefly and process them as one batch.

MAX_BATCH_LINKS = 300



# Temporary resolver/generator failures are retried internally. They are not

# exposed as frontend failures unless the link/tweet itself is permanently

# unavailable after lookup retries.

BATCH_RESOLVE_ATTEMPTS = 3

# Each chunk performs its own mode-specific quality retries.
# Run the batch once, then recover only unresolved links concurrently.
BATCH_GENERATION_ATTEMPTS = 3

BATCH_RETRY_DELAY_SECONDS = 1.0



# Super-admin add/remove flows are intentionally lightweight. They only hold

# the pending action while the user sends a Telegram ID.

_pending_admin_actions: dict[int, str] = {}
_background_tasks: set[asyncio.Task] = set()
_pending_credit_gifts: dict[int, dict] = {}
_pending_user_gifts: dict[int, dict] = {}
_pending_broadcasts: dict[int, dict] = {}
_pending_persona_prompts: set[int] = set()
_pending_persona_filters: set[int] = set()
_pending_support_tickets: set[int] = set()
_pending_support_replies: dict[int, str] = {}
_pending_support_open: dict[int, dict] = {}
_pending_support_closes: dict[int, dict] = {}
_pending_credit_purchases: set[int] = set()
_pending_credit_purchase_messages: dict[int, dict[str, int]] = {}
_pending_gas_deposits: set[int] = set()
_pending_gas_deposit_messages: dict[int, dict[str, int]] = {}
_pending_gas_purchase_inputs: dict[int, dict[str, Any]] = {}
_pending_payment_method_add: dict[int, dict[str, str]] = {}
_pending_payment_method_action: dict[int, bool] = {}
_pending_referral_campaign_time: set[int] = set()
_pending_referral_campaign_milestone: set[int] = set()
_pending_reader_logins: dict[int, dict] = {}
_pending_x_views: dict[int, dict] = {}
_pending_x_bookmarks: dict[int, dict] = {}
_pending_x_likes: dict[int, dict] = {}
_pending_x_comments: dict[int, dict] = {}
_pending_x_reposts: dict[int, dict] = {}
_pending_feedback: set[int] = set()
_pending_feedback_drafts: dict[int, str] = {}
_pending_feedback_messages: dict[int, tuple[int, int]] = {}

_pending_link_reviews: dict[tuple[int, int], dict] = {}



# (chat_id, telegram_id) -> pending collected link batch.

_pending_link_batches: dict[tuple[int, int], dict] = {}

_pending_link_batches_lock = asyncio.Lock()

# Link batches are user work, not process-local UI state. Keep the active
# collection in Postgres so a Railway deployment cannot invalidate Confirm.
async def ensure_durable_batch_schema() -> None:
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS reply_generation_recovery_alerts (
            telegram_id BIGINT PRIMARY KEY,
            sent_at TIMESTAMPTZ,
            action TEXT,
            action_at TIMESTAMPTZ,
            admin_alerted_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS durable_link_batches (
            chat_id BIGINT NOT NULL,
            telegram_id BIGINT NOT NULL,
            role TEXT NOT NULL,
            links JSONB NOT NULL DEFAULT '[]'::jsonb,
            source_message_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'collecting',
            prompt_message_id BIGINT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (chat_id, telegram_id)
        )
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_durable_link_batches_status
        ON durable_link_batches(status, updated_at)
    """)
    await pool().execute("""
        ALTER TABLE durable_link_batches
        ADD COLUMN IF NOT EXISTS resume_after_restart BOOLEAN NOT NULL DEFAULT FALSE
    """)
    await pool().execute("""
        ALTER TABLE durable_link_batches
        ADD COLUMN IF NOT EXISTS delivered_chunk_count INTEGER NOT NULL DEFAULT 0
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS durable_link_batch_queue (
            chat_id BIGINT NOT NULL,
            telegram_id BIGINT NOT NULL,
            role TEXT NOT NULL,
            links JSONB NOT NULL DEFAULT '[]'::jsonb,
            source_message_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (chat_id, telegram_id)
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS durable_x_views_sessions (
            telegram_id BIGINT PRIMARY KEY,
            state JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS durable_user_workflows (
            telegram_id BIGINT PRIMARY KEY,
            state JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # One row per user AND workflow. A prompt update can no longer replace
    # another feature's session snapshot.
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS durable_user_workflow_sessions (
            telegram_id BIGINT NOT NULL,
            workflow_key TEXT NOT NULL,
            state JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (telegram_id, workflow_key)
        )
    """)
    await pool().execute("""
        CREATE INDEX IF NOT EXISTS ix_durable_workflow_sessions_updated
        ON durable_user_workflow_sessions(updated_at)
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS signup_admin_notification_deliveries (
            telegram_id BIGINT NOT NULL,
            admin_telegram_id BIGINT NOT NULL,
            sent_at TIMESTAMPTZ,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (telegram_id, admin_telegram_id)
        )
    """)
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS referral_signup_notification_deliveries (
            referred_telegram_id BIGINT PRIMARY KEY,
            referrer_telegram_id BIGINT NOT NULL,
            claimed_at TIMESTAMPTZ,
            sent_at TIMESTAMPTZ,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # Keep user-search prompts independent from the shared in-memory workflow
    # dictionaries, which are used by many unrelated admin/user conversations.
    await pool().execute("""
        CREATE TABLE IF NOT EXISTS admin_user_search_sessions (
            telegram_id BIGINT PRIMARY KEY,
            action TEXT NOT NULL CHECK (action IN ('user_search','user_suspend_search')),
            prompt_message_id BIGINT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


def _json_list(value) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return list(value) if isinstance(value, (list, tuple)) else []


async def _load_durable_link_batch(key: tuple[int, int]) -> dict | None:
    row = await pool().fetchrow(
        """SELECT chat_id,telegram_id,role,links,source_message_ids,status,
                  prompt_message_id,resume_after_restart,delivered_chunk_count
           FROM durable_link_batches WHERE chat_id=$1 AND telegram_id=$2""",
        int(key[0]), int(key[1]),
    )
    if not row:
        return None
    links = _json_list(row["links"])
    return {
        "message": None,
        "role": str(row["role"]),
        "telegram_id": int(row["telegram_id"]),
        "links": [str(item) for item in links],
        "seen": set(str(item) for item in links),
        "source_message_ids": [int(item) for item in _json_list(row["source_message_ids"])],
        "status": str(row["status"]),
        "prompt": None,
        "prompt_message_id": int(row["prompt_message_id"]) if row["prompt_message_id"] else None,
        "resume_after_restart": bool(row["resume_after_restart"]),
        "delivered_chunk_count": int(row["delivered_chunk_count"] or 0),
    }


async def _save_durable_link_batch(key: tuple[int, int], entry: dict) -> None:
    await pool().execute(
        """INSERT INTO durable_link_batches(
               chat_id,telegram_id,role,links,source_message_ids,status,
               prompt_message_id,resume_after_restart,delivered_chunk_count,updated_at
           ) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6,$7,$8,$9,NOW())
           ON CONFLICT(chat_id,telegram_id) DO UPDATE SET
               role=EXCLUDED.role,links=EXCLUDED.links,
               source_message_ids=EXCLUDED.source_message_ids,
               status=EXCLUDED.status,prompt_message_id=EXCLUDED.prompt_message_id,
               resume_after_restart=EXCLUDED.resume_after_restart,
               delivered_chunk_count=EXCLUDED.delivered_chunk_count,
               updated_at=NOW()""",
        int(key[0]), int(key[1]), str(entry["role"]),
        json.dumps(list(entry.get("links") or [])),
        json.dumps([int(x) for x in entry.get("source_message_ids", [])]),
        str(entry.get("status") or "collecting"),
        int(entry["prompt_message_id"]) if entry.get("prompt_message_id") else None,
        bool(entry.get("resume_after_restart")),
        int(entry.get("delivered_chunk_count") or 0),
    )


async def _load_queued_link_batch(key: tuple[int, int]) -> dict | None:
    row = await pool().fetchrow(
        """SELECT role,links,source_message_ids
           FROM durable_link_batch_queue WHERE chat_id=$1 AND telegram_id=$2""",
        int(key[0]), int(key[1]),
    )
    if not row:
        return None
    return {
        "role": str(row["role"]),
        "links": [str(item) for item in _json_list(row["links"])],
        "source_message_ids": [int(item) for item in _json_list(row["source_message_ids"])],
    }


async def _save_queued_link_batch(key: tuple[int, int], entry: dict) -> None:
    await pool().execute(
        """INSERT INTO durable_link_batch_queue(
               chat_id,telegram_id,role,links,source_message_ids,updated_at
           ) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,NOW())
           ON CONFLICT(chat_id,telegram_id) DO UPDATE SET
               role=EXCLUDED.role,links=EXCLUDED.links,
               source_message_ids=EXCLUDED.source_message_ids,updated_at=NOW()""",
        int(key[0]), int(key[1]), str(entry["role"]),
        json.dumps(list(entry.get("links") or [])),
        json.dumps([int(x) for x in entry.get("source_message_ids", [])]),
    )


async def _promote_queued_link_batch(bot, key: tuple[int, int]) -> bool:
    """Move queued links into the active slot and ask the user to confirm them."""
    async with _pending_link_batches_lock:
        queued = await _load_queued_link_batch(key)
        if not queued or not queued["links"]:
            return False
        current = await _load_durable_link_batch(key)
        if current and current.get("links"):
            return False
        prompt = await bot.send_message(
            chat_id=int(key[0]),
            text=(
                "<b>Your new links are ready!</b>\n\n"
                f"{len(queued['links'])} link(s) have been collected. "
                "Confirm to start generating replies or Cancel to discard them."
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_link_batch_collection_keyboard(),
            disable_web_page_preview=True,
        )
        entry = {
            "message": None,
            "role": queued["role"],
            "telegram_id": int(key[1]),
            "links": list(queued["links"]),
            "seen": set(queued["links"]),
            "source_message_ids": list(queued["source_message_ids"]),
            "status": "collecting",
            "prompt": None,
            "prompt_message_id": int(prompt.message_id),
            "resume_after_restart": False,
            "delivered_chunk_count": 0,
        }
        await _save_durable_link_batch(key, entry)
        await pool().execute(
            "DELETE FROM durable_link_batch_queue WHERE chat_id=$1 AND telegram_id=$2",
            *key,
        )
        _pending_link_batches[key] = entry
        return True


async def restore_durable_link_batches(bot) -> int:
    rows = await pool().fetch(
        """SELECT chat_id,telegram_id,role,links,source_message_ids,status,
                  prompt_message_id,resume_after_restart
           FROM durable_link_batches
           ORDER BY updated_at"""
    )
    restored = 0
    for row in rows:
        key = (int(row["chat_id"]), int(row["telegram_id"]))
        entry = await _load_durable_link_batch(key)
        if not entry or not entry["links"]:
            await pool().execute(
                "DELETE FROM durable_link_batches WHERE chat_id=$1 AND telegram_id=$2",
                *key,
            )
            continue
        if entry["status"] == "processing" or entry.get("resume_after_restart"):
            # Restore interrupted work with the same familiar collection prompt.
            # The count is shown; the submitted URLs remain private in storage.
            entry["resume_after_restart"] = True
            entry["status"] = "collecting"
            prompt_text = (
                f"<b>{len(entry['links'])} link(s) collected.</b>\n\n"
                "Send more links or documents, then press <b>Confirm</b> to start replies."
            )
            try:
                if entry.get("prompt_message_id"):
                    await bot.edit_message_text(
                        chat_id=key[0],
                        message_id=entry["prompt_message_id"],
                        text=prompt_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=_link_batch_collection_keyboard(),
                        disable_web_page_preview=True,
                    )
                else:
                    raise RuntimeError("Saved batch has no confirmation prompt")
            except Exception:
                prompt = await bot.send_message(
                    chat_id=key[0],
                    text=prompt_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_link_batch_collection_keyboard(),
                    disable_web_page_preview=True,
                )
                entry["prompt_message_id"] = int(prompt.message_id)
            await _save_durable_link_batch(key, entry)
        _pending_link_batches[key] = entry
        restored += 1
    return restored



# Navigation is screen-local: Back buttons target explicit parent callbacks.





# Serialize generation per creator so parallel messages cannot bypass the

# external daily limit.

_user_generation_locks: dict[int, asyncio.Lock] = {}



async def _notify_super_admin_new_signup(*, bot, user, onboarding: dict) -> None:
    """Deliver signup alerts idempotently to every configured Super Admin."""
    settings = get_settings()
    profile = await repository.get_user_profile(int(user.id))
    if not profile:
        logger.warning("[SIGNUP] Cannot notify for Telegram ID %s: profile missing", user.id)
        return
    created_at = profile.get("created_at")
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    created_label = created_at.strftime("%Y-%m-%d %H:%M:%S UTC") if created_at else "Unavailable"
    username = f"@{user.username}" if getattr(user, "username", None) else "Not set"
    bonus = int(onboarding.get("signup_bonus") or 0)
    referrer = onboarding.get("referrer_telegram_id")
    referrer_label = "No referral"
    if referrer:
        referrer_profile = await repository.get_telegram_profile(int(referrer))
        referrer_username = (
            str(referrer_profile["username"]).strip().lstrip("@")
            if referrer_profile and referrer_profile.get("username")
            else ""
        )
        if referrer_username:
            referrer_label = f"@{referrer_username}"
        else:
            referrer_name = (
                str(referrer_profile["display_name"]).strip()
                if referrer_profile and referrer_profile.get("display_name")
                else ""
            )
            referrer_label = (
                f"{referrer_name} (Telegram username not set)"
                if referrer_name else "Telegram username not set"
            )
    body = (
        "🆕 <b>New Noyra Signup</b>\n\n"
        f"<b>Name:</b> {html.escape(_display_name_from_user(user))}\n"
        f"<b>Username:</b> {html.escape(username)}\n"
        f"<b>Noyra ID:</b> <code>{html.escape(str(profile.get('user_id') or 'Unavailable'))}</code>\n"
        f"<b>Telegram ID:</b> <code>{int(user.id)}</code>\n"
        f"<b>Signup time:</b> <code>{created_label}</code>\n"
        f"<b>Launch bonus claimed:</b> {bonus:,} credits\n"
        f"<b>Referred by:</b> {html.escape(referrer_label)}"
    )
    for admin_id in settings.super_admin_ids:
        admin_id = int(admin_id)
        sent = await pool().fetchval(
            "SELECT sent_at IS NOT NULL FROM signup_admin_notification_deliveries "
            "WHERE telegram_id=$1 AND admin_telegram_id=$2",
            int(user.id), admin_id,
        )
        if sent:
            continue
        try:
            await bot.send_message(admin_id, body, parse_mode=ParseMode.HTML)
            await pool().execute(
                """INSERT INTO signup_admin_notification_deliveries(
                       telegram_id,admin_telegram_id,sent_at,last_error,updated_at
                   ) VALUES($1,$2,NOW(),NULL,NOW())
                   ON CONFLICT(telegram_id,admin_telegram_id) DO UPDATE
                   SET sent_at=NOW(),last_error=NULL,updated_at=NOW()""",
                int(user.id), admin_id,
            )
            logger.info("[SIGNUP] New-user alert delivered for Telegram ID %s to Super Admin %s", user.id, admin_id)
        except Exception as exc:
            await pool().execute(
                """INSERT INTO signup_admin_notification_deliveries(
                       telegram_id,admin_telegram_id,last_error,updated_at
                   ) VALUES($1,$2,$3,NOW())
                   ON CONFLICT(telegram_id,admin_telegram_id) DO UPDATE
                   SET last_error=EXCLUDED.last_error,updated_at=NOW()""",
                int(user.id), admin_id, str(exc)[:1000],
            )
            logger.warning("[SIGNUP] Could not notify Super Admin %s for Telegram ID %s", admin_id, user.id, exc_info=True)


async def _send_referral_signup_alert(
    *, bot, user, referrer_id: int, referrer_reward: int,
    referrer_role: str, commission_percent: int, track_delivery: bool = True,
) -> bool:
    """Send one referral signup alert, with a database claim to prevent duplicates."""
    referred_id = int(user.id)
    referrer_id = int(referrer_id)
    if track_delivery:
        claim = await pool().fetchrow(
            """INSERT INTO referral_signup_notification_deliveries(
                   referred_telegram_id,referrer_telegram_id,claimed_at,updated_at
               ) VALUES($1,$2,NOW(),NOW())
               ON CONFLICT(referred_telegram_id) DO UPDATE
               SET referrer_telegram_id=EXCLUDED.referrer_telegram_id,
                   claimed_at=NOW(),last_error=NULL,updated_at=NOW()
               WHERE referral_signup_notification_deliveries.sent_at IS NULL
                 AND (referral_signup_notification_deliveries.claimed_at IS NULL
                      OR referral_signup_notification_deliveries.claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING referred_telegram_id""",
            referred_id, referrer_id,
        )
        if not claim:
            return False

    username = str(getattr(user, "username", None) or "").strip().lstrip("@")
    display_name = str(getattr(user, "first_name", None) or "A new user").strip()
    joined_line = (
        f"@{html.escape(username)} joined through your referral link."
        if username else
        f"{html.escape(display_name)} joined through your referral link."
    )
    lines = [
        "🎉 <b>New referral joined Noyra AI!</b>",
        "",
        joined_line,
    ]
    if referrer_reward > 0:
        lines.extend([
            "",
            f"<b>+{referrer_reward:,} credits</b> added to your balance.",
        ])
    if commission_percent > 0:
        lines.extend([
            "",
            f"You also earn <b>{commission_percent}% commission</b> "
            "on their successful credit purchases.",
        ])
    if referrer_reward <= 0 and commission_percent <= 0:
        lines.extend(["", "The referral has been recorded successfully."])

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Referrals", callback_data="referral:open"),
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
    ]])
    try:
        await bot.send_message(
            referrer_id, "\n".join(lines),
            parse_mode=ParseMode.HTML, reply_markup=keyboard,
        )
    except Exception as exc:
        if track_delivery:
            await pool().execute(
                """UPDATE referral_signup_notification_deliveries
                   SET claimed_at=NULL,last_error=$2,updated_at=NOW()
                   WHERE referred_telegram_id=$1 AND sent_at IS NULL""",
                referred_id, str(exc)[:1000],
            )
        logger.warning(
            "[REFERRAL] Could not notify referrer %s about new user %s",
            referrer_id, referred_id, exc_info=True,
        )
        return False

    if track_delivery:
        await pool().execute(
            """UPDATE referral_signup_notification_deliveries
               SET sent_at=NOW(),claimed_at=NULL,last_error=NULL,updated_at=NOW()
               WHERE referred_telegram_id=$1 AND referrer_telegram_id=$2""",
            referred_id, referrer_id,
        )
    return True


async def _notify_referral_signup(*, bot, user, onboarding: dict) -> None:
    """Notify both sides after a first-time referral has been recorded and rewarded."""
    referrer_id = onboarding.get("referrer_telegram_id")
    if not referrer_id:
        return

    referrer_id = int(referrer_id)
    signup_bonus = max(0, int(onboarding.get("signup_bonus") or 0))
    referral_signup_bonus = max(0, int(onboarding.get("referral_signup_bonus") or 0))
    referrer_reward = max(0, int(onboarding.get("referrer_reward") or 0))
    referrer_role = str(onboarding.get("referrer_role") or "user").lower()
    commission_percent = 25 if referrer_role == "admin" else 0 if referrer_role == "super_admin" else 5

    new_user_lines = [
        "<b>Welcome to Noyra AI! 👋</b>",
        "",
        "You joined through a referral link.",
    ]
    if signup_bonus:
        new_user_lines.append(
            f"<b>{signup_bonus:,} trial credits</b> have been added to your account."
        )
    if referral_signup_bonus:
        new_user_lines.append(
            f"<b>Referral bonus:</b> {referral_signup_bonus:,} credits have been added."
        )
    new_user_lines.extend([
        "",
        "Your X Views signup bonus is separate.",
    ])
    new_user_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
    ]])
    try:
        await bot.send_message(
            int(user.id), "\n".join(new_user_lines),
            parse_mode=ParseMode.HTML, reply_markup=new_user_keyboard,
        )
    except Exception:
        logger.warning(
            "[REFERRAL] Could not notify new user %s about signup reward",
            user.id, exc_info=True,
        )

    await _send_referral_signup_alert(
        bot=bot, user=user, referrer_id=referrer_id,
        referrer_reward=referrer_reward, referrer_role=referrer_role,
        commission_percent=commission_percent, track_delivery=True,
    )


async def recover_today_referral_signup_notifications(bot, limit: int = 500) -> int:
    """Send the updated referral alert to referrals created today in Lagos time."""
    rows = await pool().fetch(
        """SELECT uo.telegram_id,uo.referred_by,tp.username,tp.display_name,
                  referrer.role AS referrer_role,
                  COALESCE(rc.commission_percent,
                      CASE WHEN referrer.role='admin' THEN 25
                           WHEN referrer.role='super_admin' THEN 0 ELSE 5 END
                  ) AS commission_percent
           FROM user_onboarding uo
           JOIN user_accounts ua ON ua.telegram_id=uo.telegram_id
                                AND ua.role='user' AND ua.account_status='active'
           LEFT JOIN telegram_profiles tp ON tp.telegram_id=uo.telegram_id
           LEFT JOIN user_accounts referrer ON referrer.telegram_id=uo.referred_by
           LEFT JOIN referral_commission_state rc
                  ON rc.referred_telegram_id=uo.telegram_id
                 AND rc.referrer_telegram_id=uo.referred_by
           WHERE uo.referred_by IS NOT NULL
             AND uo.created_at >= (
                 date_trunc('day',NOW() AT TIME ZONE 'Africa/Lagos')
                 AT TIME ZONE 'Africa/Lagos'
             )
             AND uo.created_at < (
                 (date_trunc('day',NOW() AT TIME ZONE 'Africa/Lagos') + INTERVAL '1 day')
                 AT TIME ZONE 'Africa/Lagos'
             )
             AND NOT EXISTS (
                 SELECT 1 FROM referral_signup_notification_deliveries d
                 WHERE d.referred_telegram_id=uo.telegram_id AND d.sent_at IS NOT NULL
             )
           ORDER BY uo.created_at ASC LIMIT $1""",
        max(1, min(int(limit), 1000)),
    )
    delivered = 0
    for row in rows:
        user = type("ReferralSignupUser", (), {
            "id": int(row["telegram_id"]),
            "username": row["username"],
            "first_name": row["display_name"] or "A new user",
        })()
        role = str(row["referrer_role"] or "user").lower()
        reward = 50 if role == "user" else 0
        if await _send_referral_signup_alert(
            bot=bot, user=user,
            referrer_id=int(row["referred_by"]),
            referrer_reward=reward, referrer_role=role,
            commission_percent=int(row["commission_percent"] or 0),
            track_delivery=True,
        ):
            delivered += 1
    return delivered


async def recover_recent_signup_admin_alerts(bot, limit: int = 100) -> int:
    """Retry signup alerts missing for any currently configured Super Admin."""
    admin_ids = [int(admin_id) for admin_id in get_settings().super_admin_ids]
    if not admin_ids:
        logger.warning("[SIGNUP] Recovery skipped because no Super Admin IDs are configured")
        return 0
    rows = await pool().fetch(
        """SELECT ua.telegram_id, COALESCE(uo.signup_bonus,0) AS signup_bonus,
                  uo.referred_by, tp.username, tp.display_name
           FROM user_accounts ua
           JOIN user_onboarding uo ON uo.telegram_id=ua.telegram_id
           LEFT JOIN telegram_profiles tp ON tp.telegram_id=ua.telegram_id
           WHERE ua.role='user' AND ua.account_status='active'
             AND EXISTS (
                 SELECT 1 FROM unnest($2::bigint[]) AS configured_admin(admin_id)
                 WHERE NOT EXISTS (
                     SELECT 1 FROM signup_admin_notification_deliveries d
                     WHERE d.telegram_id=ua.telegram_id
                       AND d.admin_telegram_id=configured_admin.admin_id
                       AND d.sent_at IS NOT NULL
                 )
             )
           ORDER BY ua.created_at ASC LIMIT $1""",
        max(1, min(int(limit), 100)), admin_ids,
    )
    delivered = 0
    for row in rows:
        user = type("SignupUser", (), {
            "id": int(row["telegram_id"]),
            "username": row["username"],
            "first_name": row["display_name"] or "Noyra User",
            "last_name": None,
        })()
        onboarding = {
            "signup_bonus": int(row["signup_bonus"] or 0),
            "referrer_telegram_id": int(row["referred_by"]) if row["referred_by"] else None,
        }
        before = await pool().fetchval(
            """SELECT COUNT(*) FROM signup_admin_notification_deliveries
               WHERE telegram_id=$1 AND admin_telegram_id=ANY($2::bigint[])
                 AND sent_at IS NOT NULL""",
            int(row["telegram_id"]), admin_ids,
        )
        await _notify_super_admin_new_signup(bot=bot, user=user, onboarding=onboarding)
        after = await pool().fetchval(
            """SELECT COUNT(*) FROM signup_admin_notification_deliveries
               WHERE telegram_id=$1 AND admin_telegram_id=ANY($2::bigint[])
                 AND sent_at IS NOT NULL""",
            int(row["telegram_id"]), admin_ids,
        )
        if int(after or 0) > int(before or 0):
            delivered += 1
    return delivered



async def _notify_plan_change(
    bot, *, target_id: int, event: str, plan_name: str,
    expires_at=None, actor_id: int | None = None, notify_user: bool = True,
) -> None:
    """Notify the affected account and configured Super Admins about plan changes."""
    safe_plan = html.escape(str(plan_name or "Subscription"))
    expiry = expires_at.strftime("%d %b %Y, %H:%M UTC") if expires_at and hasattr(expires_at, "strftime") else "Not available"
    actor = f"<code>{int(actor_id)}</code>" if actor_id else "Self-service checkout"
    if event == "subscribed":
        user_text = f"<b>Subscription activated</b>\n\nPlan: <b>{safe_plan}</b>\nExpires: <b>{expiry}</b>"
        admin_text = f"<b>New subscription</b>\n\nUser ID: <code>{int(target_id)}</code>\nPlan: <b>{safe_plan}</b>\nExpires: <b>{expiry}</b>\nSource: {actor}"
    elif event == "granted":
        user_text = f"<b>Your plan has been activated</b>\n\nPlan: <b>{safe_plan}</b>\nExpires: <b>{expiry}</b>"
        admin_text = f"<b>Subscription granted or extended</b>\n\nUser ID: <code>{int(target_id)}</code>\nPlan: <b>{safe_plan}</b>\nExpires: <b>{expiry}</b>\nGranted by: {actor}"
    else:
        user_text = "<b>Your subscription has been removed</b>\n\nYour account is now using its standard access."
        admin_text = f"<b>Subscription removed</b>\n\nUser ID: <code>{int(target_id)}</code>\nPrevious plan: <b>{safe_plan}</b>\nRemoved by: {actor}"
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success",  text="My Plans", callback_data="user_plans:open"),
    ]])
    if notify_user:
        try:
            await bot.send_message(int(target_id), user_text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            logger.info("[SUBSCRIPTION] Could not notify user %s about plan change", target_id, exc_info=True)
    for admin_id in get_settings().super_admin_ids:
        try:
            await bot.send_message(int(admin_id), admin_text, parse_mode=ParseMode.HTML)
        except Exception:
            logger.warning("[SUBSCRIPTION] Could not notify Super Admin %s", admin_id, exc_info=True)


async def _notify_role_change(bot, *, target_id: int, event: str, actor_id: int) -> None:
    promoted = event == "promoted"
    user_text = (
        "<b>Your Noyra role has been updated</b>\n\nYou have been granted Admin access."
        if promoted else
        "<b>Your Noyra role has been updated</b>\n\nYour Admin access has been removed. Your account is now a standard user account."
    )
    admin_text = ("<b>User promoted to Admin</b>" if promoted else "<b>Admin access removed</b>") + f"\n\nUser ID: <code>{int(target_id)}</code>\nChanged by: <code>{int(actor_id)}</code>"
    try:
        await bot.send_message(int(target_id), user_text, parse_mode=ParseMode.HTML, reply_markup=None if promoted else await _creator_home_keyboard(int(target_id)))
    except Exception:
        logger.info("[ADMIN] Could not notify user %s about role change", target_id, exc_info=True)
    for admin_id in get_settings().super_admin_ids:
        try:
            await bot.send_message(int(admin_id), admin_text, parse_mode=ParseMode.HTML)
        except Exception:
            logger.warning("[ADMIN] Could not notify Super Admin %s", admin_id, exc_info=True)


@dataclass

class BatchItem:

    resolved: ResolvedTweet | None

    error: str | None = None





async def _role_for_with_verification(telegram_id: int) -> tuple[str | None, bool]:
    """Resolve access fully once; verified accounts use one lightweight DB read."""
    settings = get_settings()
    if telegram_id in settings.super_admin_ids:
        return "super_admin", True

    cached = await repository.get_access_verification_state(telegram_id)
    if cached and bool(cached["access_verified"]):
        role = str(cached["role"] or "user").strip().lower()
        if str(cached["account_status"] or "").lower() == "active" and role in {"user", "admin", "super_admin"}:
            return role, True
        return None, False

    # Full checks are intentionally retained for first-time or invalidated accounts.
    if await is_blocked_user(telegram_id):
        return None, False

    account = await repository.ensure_user_account(telegram_id)
    if not account or str(account["account_status"]).lower() != "active":
        return None, False

    # Dedicated admin grants are authoritative for admins added in Noyra.
    if await repository.is_reply_admin(telegram_id):
        role = "admin"
    else:
        legacy = await repository.get_access(telegram_id)
        if legacy and not bool(legacy["active"]):
            return None, False

        role = str(account["role"] or "user").strip().lower()
        if role not in {"user", "admin", "super_admin"}:
            logger.warning("[ACCESS] Invalid stored account role for Telegram ID %s: %s", telegram_id, role)
            return None, False

        # Older migrations copied admin roles into user_accounts. Clean up stale
        # admin roles after the corresponding active admin grant has been revoked.
        legacy_admin = bool(
            legacy
            and bool(legacy["active"])
            and str(legacy["role"] or "").strip().lower() == "admin"
        )
        if role == "admin" and not legacy_admin:
            await repository.demote_user_account_to_user(telegram_id)
            role = "user"

    if role in {"user", "admin"}:
        linked = await x_identity.get_linked_account(telegram_id)
        if linked:
            if await repository.mark_access_verified(telegram_id):
                return role, True
            # Authorization changed while verification was being recorded.
            # Fail closed; the next update will re-run the full checks.
            return None, False
        return role, False

    return role, False


async def role_for(telegram_id: int) -> str | None:
    role, _verified = await _role_for_with_verification(telegram_id)
    return role


def _display_name_from_user(

    user,

) -> str:

    name = (

        getattr(

            user,

            "full_name",

            None,

        )

        or getattr(

            user,

            "first_name",

            None,

        )

        or "there"

    )



    return str(name).strip() or "there"





async def _remember_user(

    user,

) -> None:

    if not user:

        return



    try:

        await repository.upsert_telegram_profile(

            int(user.id),

            display_name=_display_name_from_user(

                user

            ),

            username=getattr(

                user,

                "username",

                None,

            ),

        )

    except Exception:

        logger.exception(

            "[PROFILE] Could not store Telegram profile for %s",

            getattr(

                user,

                "id",

                "unknown",

            ),

        )





def _admin_panel_keyboard(*, is_super_admin: bool, has_active_subscription: bool = False) -> InlineKeyboardMarkup:
    if is_super_admin:
        rows = [
            [
                InlineKeyboardButton(style="success",  text="Manage Users", callback_data="reply_admin:users"),
                InlineKeyboardButton(style="success",  text="System / Bot Status", callback_data="reply_admin:status"),
            ],
            [
                InlineKeyboardButton(style="success",  text="My Referral", callback_data="referral:open"),
            ],
            [
                InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open"),
                InlineKeyboardButton(style="success",  text="Referral Report", callback_data="super_report:referrals:0"),
            ],
        ]
    else:
        rows = [
            [
                InlineKeyboardButton(style="success",  text="Manage Users", callback_data="reply_admin:users"),
                InlineKeyboardButton(style="success",  text="System / Bot Status", callback_data="reply_admin:status"),
            ],
            [
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Plans", callback_data="user_plans:open"),
            ],
            *([] if has_active_subscription else [[InlineKeyboardButton(style="success",  text="Subscribe", callback_data="subscribe:open")]]),
            [
                InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open"),
                InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            ],
        ]

    if is_super_admin:
        rows.extend([
            [
                InlineKeyboardButton(style="success",  text="Credits", callback_data="super_report:credits:0"),
            ],
            [
                InlineKeyboardButton(style="success",  text="Send Credit", callback_data="reply_admin:gift"),
                InlineKeyboardButton(style="success",  text="Broadcast", callback_data="reply_admin:broadcast"),
            ],
            [
                InlineKeyboardButton(style="success",  text="𝕏 Boost Panel", callback_data="xviews_admin:open"),
            ],
            [
                InlineKeyboardButton(style="success",  text="← Main Dashboard", callback_data="user_dashboard:open"),
            ],
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def _back_to_admin_keyboard(callback_data: str) -> InlineKeyboardMarkup:

    return InlineKeyboardMarkup(

        inline_keyboard=[

            [

                InlineKeyboardButton(style="success",  

                    text="← Back",

                    callback_data=callback_data,

                )

            ]

        ]

    )





REPLY_STYLE_META = {
    "balanced": {
        "label": "Balanced",
        "range": "4–7 words",
    },
    "standard": {
        "label": "Standard",
        "range": "7–11 words",
    },
    "detailed": {
        "label": "Detailed",
        "range": "11–15 words",
    },
}



async def _creator_home_keyboard(
    telegram_id: int,
    *,
    is_super_admin: bool = False,
    has_active_subscription: bool | None = None,
) -> InlineKeyboardMarkup:
    # Super Admin receives subscriber dashboard access without a paid plan.
    if is_super_admin:
        has_active_subscription = True
    elif has_active_subscription is None:
        has_active_subscription = bool(await subscriptions.get_subscription(telegram_id))
    rows = []
    if is_super_admin:
        rows.append([InlineKeyboardButton(style="success",  text="Revenue", callback_data="super_revenue:open")])
    rows.extend([
        [
            InlineKeyboardButton(style="success",  text="𝕏 Boost", callback_data="xboost:open"),
            InlineKeyboardButton(style="success",  text="Gas", callback_data="gas:open"),
        ],
        [InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open")],
        [
            InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            InlineKeyboardButton(style="success",  text="My Plans", callback_data="user_plans:open"),
        ],
    ])
    if is_super_admin:
        rows.append([InlineKeyboardButton(style="success",  text="System", callback_data="super_admin:system")])
    elif not has_active_subscription:
        rows.append([InlineKeyboardButton(style="success",  text="Subscribe", callback_data="subscribe:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _subscription_tier_label(active: dict | None) -> str | None:
    if not active:
        return None
    plan_id = str(active.get("plan_id") or "").lower()
    tier_by_plan = {
        "standard_1m": "Plus Subscriber",
        "standard_3m": "Premium Subscriber",
        "standard_6m": "Super Subscriber",
        "3m": "Premium Subscriber",
        "6m": "Super Subscriber",
        "1y": "Ultra Subscriber",
    }
    if plan_id in tier_by_plan:
        return tier_by_plan[plan_id]
    days = int(active.get("duration_days") or 0)
    if days <= 45:
        return "Plus Subscriber"
    if days <= 135:
        return "Premium Subscriber"
    if days <= 270:
        return "Super Subscriber"
    return "Ultra Subscriber"


async def _user_dashboard_data(telegram_id: int):
    """Fetch independent dashboard values concurrently to avoid serial DB round trips."""
    return await asyncio.gather(
        repository.get_creator_daily_delivered_count(telegram_id),
        repository.get_credit_balances(telegram_id),
        subscriptions.get_subscription(telegram_id),
        repository.is_maintenance_mode(),
    )


async def _user_dashboard_text(
    telegram_id: int,
    display_name: str,
    *,
    dashboard_data=None,
) -> str:
    if dashboard_data is None:
        dashboard_data = await _user_dashboard_data(telegram_id)
    today, balances, active_subscription, maintenance_mode = dashboard_data
    subscription_tier = _subscription_tier_label(active_subscription)
    maintenance_banner = (
        "\n\n<b>UNDER MAINTENANCE</b>\n"
        "Reply generation is temporarily unavailable. Your dashboard and settings remain accessible."
        if maintenance_mode else ""
    )
    daily_limit = int(
        balances.get("daily_limit")
        or (active_subscription.get("daily_allowance") if active_subscription else 5)
        or 5
    )
    daily_remaining = min(daily_limit, max(0, int(balances.get("daily") or 0)))
    daily_allowance_value = (
        f"<b>Daily Free:</b> <code>{daily_remaining:,}/{daily_limit:,}</code> "
        f"<code>(resets at 00:00 UTC)</code>\n\n"
    )
    wallet_lines = (
        f"<b>Total credits:</b> <code>{balances['purchased']:,}</code>\n"
        if balances["purchased"] > 0 else "<b>Total credits:</b> <code>0</code>\n"
    )
    if balances.get("trial", 0) > 0:
        wallet_lines += f"<b>Trial credits:</b> <code>{balances['trial']:,}</code>\n"
    if subscription_tier:
        account_value = (
            f"<b>Tier:</b> <code>{html.escape(subscription_tier)}</code>\n"
            + wallet_lines + daily_allowance_value
        )
    else:
        account_value = wallet_lines + daily_allowance_value
    safe_name = html.escape(str(display_name).strip() or "there")
    return (
        f"Welcome back, <code>{safe_name}</code>!{maintenance_banner}\n\n"
        + account_value
        + f"<b>Today's activity:</b> <code>{today}</code> <code>replies generated</code>\n\n"
        + "<code>Send 𝕏 post links, .txt files, or forward links to generate replies.</code>"
    )


@router.callback_query(F.data == "user_persona:open")
async def user_persona_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    persona = creator_style(call.from_user.id)
    style = await repository.get_creator_reply_style(call.from_user.id)
    meta = REPLY_STYLE_META.get(style, REPLY_STYLE_META["balanced"])
    custom_prompt = await repository.get_creator_custom_prompt(call.from_user.id)
    filter_words = await repository.get_creator_filter_words(call.from_user.id)
    role = await role_for(call.from_user.id)
    reply_mode = await repository.get_creator_reply_mode(call.from_user.id, role)
    mode_label = _REPLY_MODE_DETAILS[reply_mode][0]
    details = [
        "<b>My Persona</b>",
        "",
        f"<b>Voice:</b> {html.escape(persona['formality'].title())}",
        f"<b>Conversation:</b> {html.escape(persona['rhythm'].title())}",
        f"<b>Opening:</b> {html.escape(persona['opening_style'].title())}",
        f"<b>Confidence:</b> {html.escape(persona['certainty'].title())}",
        f"<b>Writing:</b> {html.escape(persona['casing'].title())}",
        f"<b>Punctuation:</b> {html.escape(persona['punctuation'].title())}",
        f"<b>Questions:</b> {html.escape(persona['question_frequency'].title())}",
        f"<b>Reply length:</b> {html.escape(meta['label'])} · {html.escape(meta['range'])}",
        f"<b>Reply mode:</b> {html.escape(mode_label)}",
        "",
        "<b>Custom reply prompt</b>",
        html.escape(custom_prompt) if custom_prompt else "<i>No custom prompt added yet.</i>",
        "",
        "<b>Filter Words</b>",
        html.escape(", ".join(filter_words)) if filter_words else "<i>No blocked words or phrases saved.</i>",
    ]
    await call.message.edit_text(
        "\n".join(details),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Reply Mode", callback_data="reply_mode:open"),
                InlineKeyboardButton(style="success",  text="Edit Prompt", callback_data="user_persona:prompt"),
            ],
            [InlineKeyboardButton(style="success",  text="My Referrals", callback_data="referral:open")],
            [
                InlineKeyboardButton(style="success",  text="Reply Style", callback_data="reply_style:open"),
                InlineKeyboardButton(style="success",  text="Filter Words", callback_data="user_persona:filters"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "user_persona:filters")
async def user_persona_filters_start(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_persona_filters.add(call.from_user.id)
    current = await repository.get_creator_filter_words(call.from_user.id)
    await call.message.edit_text(
        "<b>My Persona · Filter Words</b>\n\n"
        "Send words or phrases Noyra must never include in your replies. "
        "Separate entries with commas or new lines.\n\n"
        "Up to 40 entries, 80 characters each. Use the buttons below to cancel "
        "or clear all saved filters.\n\n"
        + ("Current filters:\n" + html.escape("\n".join(current)) if current else "No filters saved yet."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="user_persona:filters_cancel"),
            InlineKeyboardButton(style="success",  text="Clear", callback_data="user_persona:filters_clear"),
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "user_persona:filters_cancel")
async def user_persona_filters_cancel(call: CallbackQuery):
    _pending_persona_filters.discard(call.from_user.id)
    if call.message:
        await call.message.edit_text("Filter words left unchanged.")
    await call.answer("Cancelled.")


@router.callback_query(F.data == "user_persona:filters_clear")
async def user_persona_filters_clear(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await repository.set_creator_filter_words(call.from_user.id, [])
    _pending_persona_filters.discard(call.from_user.id)
    if call.message:
        await call.message.edit_text("Your filter words have been cleared.")
    await call.answer("Filters cleared.")


@router.callback_query(F.data == "user_persona:prompt")
async def user_persona_prompt_start(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_persona_prompts.add(call.from_user.id)
    current = await repository.get_creator_custom_prompt(call.from_user.id)
    await call.message.answer(
        "Send the instructions you want Noyra to follow when writing replies.\n\n"
        "Describe your voice, tone, preferred wording, or things to avoid. "
        "Keep it under 1,200 characters. Send /cancel to leave it unchanged, "
        "or /clear to remove your saved prompt.\n\n"
        + (f"Current prompt:\n{current}" if current else "No custom prompt is saved yet.")
    )
    await call.answer()


def _link_review_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Regenerate Replies", callback_data="link_review:regenerate_all"),
        InlineKeyboardButton(style="success",  text="View Previous Replies", callback_data="link_review:view_previous"),
    ]])


async def _send_link_review_items(*, bot, chat_id: int, telegram_id: int, items: list[dict]) -> None:
    if not items:
        return
    timeout = await repository.get_link_review_timeout(telegram_id)
    mapping = {str(x["tweet_id"]): {"url": str(x["url"]), "reason": str(x["reason"])} for x in items}
    lines = [
        "<b>Previously generated / repeated links</b>",
        "These links were held back so your new links could be processed first.",
        "",
    ]
    for n, item in enumerate(items, 1):
        url = str(item["url"])
        lines.append(f'{n}. <a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>')
        lines.append(f'   <i>Reason: {html.escape(str(item["reason"]))}</i>')
    lines.extend([
        "",
        "Choose what you want Noyra to do with this batch.",
        f"This review expires in {timeout} minute(s) if no option is selected.",
    ])
    body = "\n".join(lines)
    markup = _link_review_keyboard()
    if len(body) <= 3900:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=body,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )
    else:
        # Telegram text messages are limited to 4096 characters. Keep all
        # duplicate links together in one review item by attaching a text file.
        document = BufferedInputFile(
            body.encode("utf-8"),
            filename="noyra-previous-links.txt",
        )
        sent = await bot.send_document(
            chat_id=chat_id,
            document=document,
            caption=f"Previously generated / repeated links: {len(items)} links. "
                    f"Choose an action below. Expires in {timeout} minute(s).",
            reply_markup=markup,
        )
    key = (chat_id, sent.message_id)
    _pending_link_reviews[key] = {"telegram_id": telegram_id, "items": mapping}
    asyncio.create_task(_expire_link_review(bot, key, timeout))


def _history_result_block(url: str, reply_text: str, number: int) -> str:
    return (f'{number}. <a href="{html.escape(url, quote=True)}"><b>Reply on 𝕏</b></a>\n\n'
            f'<code>{html.escape(reply_text.strip())}</code>')


async def _close_link_review(call: CallbackQuery, key: tuple[int, int]) -> None:
    """Remove the completed review step instead of leaving a dead button-only prompt."""
    _pending_link_reviews.pop(key, None)
    try:
        await call.message.delete()
    except Exception:
        # If Telegram no longer allows deletion, at least remove stale controls.
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            logger.debug("[REVIEW] Could not clean up completed review message", exc_info=True)


async def _send_previous_review_replies(call: CallbackQuery, items: dict[str, dict]) -> None:
    rows = await repository.get_user_delivered_replies(call.from_user.id, list(items))
    latest = {str(row["tweet_id"]): row for row in rows}
    blocks, missing = [], []
    for tweet_id, item in items.items():
        row = latest.get(str(tweet_id))
        if row:
            blocks.append(_history_result_block(str(item["url"]), str(row["reply_text"]), len(blocks) + 1))
        else:
            missing.append(str(item["url"]))
    if blocks:
        for chunk in _split_result_blocks(blocks):
            await call.message.answer("<b>Your previous replies</b>\n\n" + chunk,
                parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if missing:
        await call.message.answer(
            f"{len(missing)} link(s) have no saved reply in your history. "
            "They may have been repeated only within this submission."
        )


async def _regenerate_review_batch(call: CallbackQuery, items: dict[str, dict], *, role: str) -> None:
    if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
        await call.answer("Noyra AI is under maintenance. Your saved links remain available.", show_alert=True)
        await call.message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
        return
    telegram_id = call.from_user.id
    failed, blocks = {}, []
    delivered_replies = []
    await call.answer("Regenerating replies for this batch…")
    try:
        async with _generation_lock(telegram_id):
            payment_mode = role in {"user", "admin"}
            credit_cost = await repository.get_reply_credit_cost(telegram_id, role) if payment_mode else 0
            selected = list(items.items())
            unlimited = False
            if payment_mode and not unlimited:
                balance = await repository.get_credit_balance(telegram_id)
                selected = selected[:balance // credit_cost]
                failed.update(dict(list(items.items())[len(selected):]))
            else:
                remaining = await _external_daily_remaining(role=role, telegram_id=telegram_id)
                if remaining is not None:
                    selected = selected[:remaining]
                    failed.update(dict(list(items.items())[len(selected):]))
            if not selected:
                notice = "You're out of credits. Use /purchase to top up." if payment_mode else "Your daily successful-reply allowance has been reached."
                await call.message.answer(notice)
                return
            resolved_rows = await resolve_tweet_links(
                [item["url"] for _, item in selected],
                role=role,
            )
            if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                await call.message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
                return
            for (tweet_id, item), resolved in zip(selected, resolved_rows):
                if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                    await call.message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
                    return
                if not isinstance(resolved, ResolvedTweet):
                    failed[tweet_id] = item
                    continue
                try:
                    async with _typing_action(call.bot, call.message.chat.id):
                        generated = await generate_reply(
                            telegram_id=telegram_id,
                            tweet=resolved.as_dict(),
                            role=role,
                        )
                    delivered_replies.append(generated)
                    blocks.append(_result_block(resolved, generated, number=len(blocks) + 1))
                except Exception:
                    logger.exception("[REVIEW] Regeneration failed for tweet %s", tweet_id)
                    failed[tweet_id] = item
    except Exception:
        logger.exception("[REVIEW] Could not regenerate review batch")
        await call.message.answer("Could not regenerate this batch right now. Please try again.")
        return
    if blocks:
        for chunk in _split_result_blocks(blocks):
            await call.message.answer(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if payment_mode:
        for generated in delivered_replies:
            charged = await repository.debit_credits(
                telegram_id,
                credit_cost,
                reference=f"reply:{generated.request_id}",
            )
            if not charged:
                logger.error("[CREDITS] Review reply delivered but debit failed user=%s request=%s", telegram_id, generated.request_id)
    if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true":
        await call.message.answer(PROVIDER_PAUSE_USER_NOTICE)
    if failed:
        await call.message.answer(
            f"{len(failed)} link(s) could not be regenerated or exceeded your available credits/allowance. "
            "Use /purchase if you need more credits."
        )
    await _close_link_review(call, (call.message.chat.id, call.message.message_id))


async def _expire_link_review(bot, key: tuple[int, int], timeout: int) -> None:
    await asyncio.sleep(timeout * 60)
    if _pending_link_reviews.pop(key, None) is None:
        return
    try:
        await bot.delete_message(chat_id=key[0], message_id=key[1])
    except Exception:
        logger.debug("[REVIEW] Could not delete expired review message", exc_info=True)


@router.callback_query(F.data.in_({"link_review:regenerate_all", "link_review:view_previous"}))
async def link_review_action(call: CallbackQuery):
    key = (call.message.chat.id, call.message.message_id)
    pending = _pending_link_reviews.get(key)
    if not pending or int(pending["telegram_id"]) != int(call.from_user.id):
        await call.answer("This review has expired. Send the links again.", show_alert=True)
        return
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this action.", show_alert=True)
        return
    action_parts = call.data.split(":")
    action = action_parts[1] if len(action_parts) > 1 else "open"
    try:
        analytics_page = max(0, int(action_parts[2])) if len(action_parts) > 2 else 0
    except (TypeError, ValueError):
        analytics_page = 0
    items = dict(pending["items"])
    if action == "view_previous":
        await call.answer("Loading previous replies…")
        await _send_previous_review_replies(call, items)
        await _close_link_review(call, key)
    elif action == "regenerate_all":
        await _regenerate_review_batch(call, items, role=role)
    else:
        await call.answer("Unknown review action.", show_alert=True)



def _credits_purchase_keyboard(*, allow_gifting: bool = True, allow_purchase: bool = True) -> InlineKeyboardMarkup:
    actions = []
    if allow_purchase:
        actions.append(InlineKeyboardButton(style="success",  text="Purchase Credits", callback_data="credits:amounts"))
    if allow_gifting:
        actions.append(InlineKeyboardButton(style="success",  text="Gift Credits", callback_data="usergift:start"))
    rows = [actions] if actions else []
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_credits(target, telegram_id: int) -> None:
    role = await role_for(telegram_id)
    balances = await repository.get_credit_balances(telegram_id)
    # Temporary production diagnostic: log only the database hostname and the
    # account's raw trial row, never the connection string or credentials.
    try:
        database_url = str(get_settings().DATABASE_URL or "")
        database_host = database_url.split("@", 1)[-1].split("/", 1)[0].split("?", 1)[0]
        async with pool().acquire() as conn:
            db_probe = await conn.fetchrow(
                """SELECT current_database() AS database_name,
                          current_user AS database_role,
                          (SELECT balance FROM trial_credit_accounts WHERE telegram_id=$1) AS raw_trial_balance,
                          (SELECT expires_at>NOW() FROM trial_credit_accounts WHERE telegram_id=$1) AS trial_active""",
                int(telegram_id),
            )
        logger.warning(
            "[CREDITS_DB_DIAG] telegram_id=%s trial_display=%s database=%s role=%s host=%s raw_trial=%s active=%s",
            telegram_id, balances.get("trial"), db_probe["database_name"],
            db_probe["database_role"], database_host,
            db_probe["raw_trial_balance"], db_probe["trial_active"],
        )
    except Exception:
        logger.exception("[CREDITS_DB_DIAG] Diagnostic probe failed for telegram_id=%s", telegram_id)
    daily_label = "Subscription credits" if int(balances["daily_limit"]) == 500 else ("Daily allowance" if role == "admin" else "Daily free")
    cost = await repository.get_reply_credit_cost(telegram_id, role)
    giftable_balance = await repository.get_giftable_balance(telegram_id)
    x_views_bonus = await repository.get_x_views_bonus_status(telegram_id)
    bonus_line = ""
    whitelisted = await is_credit_purchase_whitelisted(int(telegram_id))
    if x_views_bonus:
        expires_at = x_views_bonus.get("expires_at")
        bonus_expiry = (
            "Never"
            if expires_at and getattr(expires_at, "year", 0) >= 9999
            else expires_at.strftime("%d %b %Y, %H:%M UTC")
            if expires_at else "expiry not available"
        )
        bonus_line = (
            f"X Views bonus: <b>{int(x_views_bonus['available_credits']):,}</b> credits "
            f"(X Views only; expires {bonus_expiry})\n"
        )
    text = (
        "<b>Noyra Credits</b>\n\n"
        f"Available: <b>{balances['total']:,}</b> credits\n\n"
        f"Trial credits: <b>{balances.get('trial', 0):,}</b>\n\n"
        f"P•C · Paid credits: <b>{balances.get('paid', balances['purchased']):,}</b> credits\n\n"
        f"G•C · Bonus credits: <b>{balances.get('bonus', 0):,}</b> credits (reply generation only) · "
        f"Daily: <b>{min(int(balances['daily']), int(balances['daily_limit']))}/{balances['daily_limit']}</b>\n\n"
        + bonus_line.replace("\n", "\n\n")
        + f"Giftable P•C: <b>{giftable_balance:,}</b>\n\n"
        + f"{cost} credit(s) per successful reply\n\n"
        + "Purchase credits or send transferable credits to another Noyra user.\n\n"
        + (
            "Special purchase rate: <b>₦1,000 / 1,000 credits</b> · <b>$0.75 / 1,000 credits</b>."
            if whitelisted else "Rate: 1,000 credits = $1.00."
        )
    )
    keyboard = _credits_purchase_keyboard(
        allow_gifting=(role == "user"),
        allow_purchase=(role in {"user", "admin"}),
    )
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    else:
        await target.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


SUPER_ADMIN_REPORT_PAGE_SIZE = 10
SUPER_ADMIN_CREDIT_PAGE_SIZE = 5


def _super_admin_report_keyboard(report: str, offset: int, has_previous: bool, has_next: bool, *, auto_enabled: bool = False, page_size: int = SUPER_ADMIN_REPORT_PAGE_SIZE) -> InlineKeyboardMarkup:
    nav = []
    if has_previous:
        nav.append(InlineKeyboardButton(style="success",  text="← Previous", callback_data=f"super_report:{report}:{max(0, offset-page_size)}"))
    if has_next:
        nav.append(InlineKeyboardButton(style="success",  text="Next →", callback_data=f"super_report:{report}:{offset+page_size}"))
    rows = [nav] if nav else []
    if report == "credits":
        rows.append([InlineKeyboardButton(style="success",  text="Purchase Whitelist", callback_data="credit_whitelist:open")])
    if report == "referrals":
        rows.extend([
            [
                InlineKeyboardButton(style="success",  text="Send Now", callback_data="refcampaign:send"),
                InlineKeyboardButton(style="success",  text=f"Auto Delivery: {'ON' if auto_enabled else 'OFF'}", callback_data="refcampaign:toggle"),
            ],
            [
                InlineKeyboardButton(style="success",  text="Set Daily Time", callback_data="refcampaign:time"),
                InlineKeyboardButton(style="success",  text="Campaign Stats", callback_data="refcampaign:stats"),
            ],
            [InlineKeyboardButton(style="success",  text="Set Milestone Bonus", callback_data="refcampaign:milestone")],
        ])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="super_admin:system")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_super_admin_referral_overview(target, offset: int) -> None:
    page = await repository.get_super_admin_referral_overview(SUPER_ADMIN_REPORT_PAGE_SIZE, offset)
    total = int(page["total"])
    rows = page["items"]
    lines = [
        "<b>All Users · Referral Overview</b>",
        "",
        f"Registered accounts: <b>{total:,}</b>",
        f"Referrers: <b>{page['referrers']:,}</b> · Total referrals: <b>{page['total_referrals']:,}</b>",
        f"Referral rewards issued: <b>{page['total_rewards']:,}</b> credits",
        "",
    ]
    if not rows:
        lines.append("No user records found.")
    for index, row in enumerate(rows, offset + 1):
        name = str(row.get("display_name") or "Unknown")
        username = str(row.get("username") or "").strip()
        handle = f" · @{html.escape(username)}" if username else ""
        lines.append(
            f"<b>{index}. {html.escape(name)}</b>{handle}\n"
            f"Referrals: <b>{int(row['referrals']):,}</b> · Rewards: <b>{int(row['rewards']):,}</b> credits\n"
            f"Noyra ID: <code>{html.escape(str(row.get('user_id') or 'Pending'))}</code> · TG: <code>{int(row['telegram_id'])}</code>"
        )
        lines.append("")
    campaign_settings = await referral_campaigns.get_campaign_settings()
    lines.extend([
        "",
        "<b>Referral Campaign Delivery</b>",
        f"Automatic delivery: <b>{'ON' if campaign_settings['auto_enabled'] else 'OFF'}</b>",
        f"Daily send time: <b>{html.escape(str(campaign_settings['daily_time']))} UTC</b>",
        (
            f"Milestone: <b>{html.escape(str(campaign_settings['milestone_count']))} referrals</b> · "
            f"Bonus: <b>{html.escape(str(campaign_settings['milestone_reward']))}</b>"
            if campaign_settings["milestone_count"] and campaign_settings["milestone_reward"]
            else "Milestone bonus: <b>Not configured</b>"
        ),
    ])
    text_body = "\n".join(lines).strip()
    markup = _super_admin_report_keyboard(
        "referrals", offset, offset > 0, offset + len(rows) < total,
        auto_enabled=bool(campaign_settings["auto_enabled"]),
    )
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text_body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await target.answer(text_body, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _show_super_admin_credit_overview(target, offset: int) -> None:
    page = await repository.get_super_admin_credit_overview(SUPER_ADMIN_CREDIT_PAGE_SIZE, offset)
    total = int(page["total"])
    rows = page["items"]
    lines = [
        "<b>All Users · Credit Overview</b>",
        "",
        f"<code>Registered accounts: {total:,}</code>",
        f"<code>Wallet balance: {page['total_wallet']:,}</code>",
        f"<code>Available credits: {page['total_available']:,}</code>",
        f"<code>P•C: {page['total_paid']:,}</code> · <code>G•C: {page['total_bonus']:,}</code>",
        f"<code>Sub remaining: {page['total_subscription']:,}</code> · <code>Daily remaining: {page['total_daily']:,}</code>",
        "",
    ]
    if not rows:
        lines.append("No user records found.")
    for index, row in enumerate(rows, offset + 1):
        name = str(row.get("display_name") or "Unknown")
        username = str(row.get("username") or "").strip()
        handle = f" · @{html.escape(username)}" if username else ""
        subscription_line = (
            f" · <code>Sub: {int(row['subscription_remaining']):,}/{int(row['subscription_limit']):,}</code>"
            if row["has_subscription"] else ""
        )
        lines.append(
            f"<b>{index}. {html.escape(name)}</b>{handle}\n\n"
            f"<code>Bal: {int(row['available']):,}</code> · <code>P•C: {int(row['paid']):,}</code> · "
            f"<code>G•C: {int(row['bonus']):,}</code> • <code>Daily: {int(row['daily']):,}/{int(row['daily_limit']):,}</code>{subscription_line}\n"
            f"<code>Noyra ID: {html.escape(str(row.get('user_id') or 'Pending'))}</code> · <code>TG: {int(row['telegram_id'])}</code>"
        )
        lines.append("")
    text_body = "\n".join(lines).strip()
    markup = _super_admin_report_keyboard(
        "credits", offset, offset > 0, offset + len(rows) < total,
        page_size=SUPER_ADMIN_CREDIT_PAGE_SIZE,
    )
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text_body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await target.answer(text_body, parse_mode=ParseMode.HTML, reply_markup=markup)


@router.callback_query(F.data.startswith("xviews_admin:"))
async def super_admin_x_views_panel(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    action_parts = call.data.split(":")
    action = action_parts[1] if len(action_parts) > 1 else "open"
    analytics_page = 0
    if action == "analytics_page":
        try:
            analytics_page = max(0, int(action_parts[2])) if len(action_parts) > 2 else 0
        except (TypeError, ValueError):
            analytics_page = 0
    if action in {"cancel_confirm", "cancel"} and len(action_parts) >= 3:
        order_id = action_parts[2].strip()
        try:
            order = await repository.get_x_views_order(order_id)
        except (TypeError, ValueError):
            order = None
        if not order:
            await call.answer("Order not found.", show_alert=True)
            return
        order_status = str(order.get("status") or "").strip().lower()
        provider = str(order.get("provider") or "").strip().lower()
        provider_order_id = str(order.get("provider_order_id") or "").strip()
        if order_status not in {"submitting", "pending", "processing", "checking", "in_progress", "partial"}:
            await call.answer("This order is no longer cancellable.", show_alert=True)
            return
        if provider != "owlet" or not provider_order_id.isdigit():
            await call.answer("Only active Owlet orders can be cancelled here.", show_alert=True)
            return
        if action == "cancel_confirm":
            await call.message.edit_text(
                "<b>Confirm X Views Cancellation</b>\n\n"
                f"Order: <code>{html.escape(order_id[:8].upper())}</code>\n"
                f"Owlet ID: <code>{html.escape(provider_order_id)}</code>\n"
                f"Quantity: <code>{int(order.get('quantity') or 0):,} views</code>\n"
                f"Credits: <code>{int(order.get('credits') or 0):,}</code>\n\n"
                "Noyra will request cancellation from Owlet. Credits will only be refunded after Owlet confirms cancellation.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(style="danger", text="Confirm Cancellation", callback_data=f"xviews_admin:cancel:{order_id}")],
                    [InlineKeyboardButton(style="success", text="← Back to Processing", callback_data="xviews_admin:orders:processing:0")],
                ]),
            )
            await call.answer()
            return

        await call.answer("Requesting cancellation from Owlet...")
        try:
            response = await owlet_client.cancel_orders([provider_order_id])
        except OwletError as exc:
            await call.message.edit_text(
                "<b>Owlet cancellation request failed.</b>\n\n"
                f"{html.escape(str(exc))}\n\n"
                "The order remains Processing and credits remain reserved.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="← Processing Orders", callback_data="xviews_admin:orders:processing:0")
                ]]),
            )
            return

        result_item = None
        if isinstance(response, list):
            result_item = next(
                (item for item in response if isinstance(item, dict) and str(item.get("order")) == provider_order_id),
                response[0] if response and isinstance(response[0], dict) else None,
            )
        elif isinstance(response, dict):
            result_item = response
        cancel_result = result_item.get("cancel") if isinstance(result_item, dict) else None
        cancel_error = (
            cancel_result.get("error") if isinstance(cancel_result, dict)
            else (result_item.get("error") if isinstance(result_item, dict) else None)
        )
        accepted = not cancel_error and str(cancel_result).strip().lower() in {"1", "true", "success", "accepted"}
        if not accepted:
            detail = str(cancel_error or cancel_result or response or "Owlet did not confirm the cancellation request")
            await call.message.edit_text(
                "<b>Owlet could not cancel this order.</b>\n\n"
                f"{html.escape(detail)[:700]}\n\n"
                "The order remains Processing. No credits were refunded.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="← Processing Orders", callback_data="xviews_admin:orders:processing:0")
                ]]),
            )
            return

        # The cancel endpoint returned an accepted result. Record this explicitly
        # and alert every configured Super Admin before checking final provider status.
        logger.info(
            "[X_VIEWS] Owlet received cancellation request: order=%s owlet_order_id=%s requested_by=%s",
            order_id[:8], provider_order_id, call.from_user.id,
        )
        admin_alert = (
            "<b>Owlet Received Cancellation Request</b>\n\n"
            f"<b>Noyra Order:</b> <code>{html.escape(order_id[:8].upper())}</code>\n"
            f"<b>Owlet Order:</b> <code>{html.escape(provider_order_id)}</code>\n"
            f"<b>Quantity:</b> <code>{int(order.get('quantity') or 0):,} views</code>\n"
            f"<b>Credits held:</b> <code>{int(order.get('credits') or 0):,}</code>\n\n"
            "Owlet accepted the cancellation request. Final cancellation is still pending provider status confirmation; no refund has been issued yet."
        )
        for admin_id in sorted(get_settings().super_admin_ids):
            try:
                await call.bot.send_message(int(admin_id), admin_alert, parse_mode=ParseMode.HTML)
            except Exception:
                logger.exception(
                    "[X_VIEWS] Could not send Owlet cancellation-request alert to Super Admin %s for order %s",
                    admin_id, order_id[:8],
                )

        try:
            fresh = await owlet_client.order_status(provider_order_id)
        except OwletError:
            fresh = None
        fresh_status = (
            str(fresh.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
            if isinstance(fresh, dict) else ""
        )
        if fresh_status in {"cancelled", "canceled"}:
            await repository.update_x_views_order(
                order_id, status="cancelled", provider_response=fresh,
            )
            order["status"] = "cancelled"
            order["provider_response"] = fresh
            await _notify_failed_order(
                call.bot, order,
                reason="Order cancelled by customer; Owlet confirmed cancellation.",
            )
            updated = await repository.get_x_views_order(order_id)
            final_status = str((updated or {}).get("status") or "cancelled").lower()
            refunded_text = (
                "The order is cancelled and the customer's credits have been refunded. The customer notification was sent."
                if final_status == "refunded"
                else "The order is cancelled. The refund needs manual review; no refund confirmation was sent."
            )
            await call.message.edit_text(
                "<b>Owlet Cancellation Confirmed</b>\n\n"
                f"Order: <code>{html.escape(order_id[:8].upper())}</code>\n"
                f"{html.escape(refunded_text)}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="← Processing Orders", callback_data="xviews_admin:orders:processing:0"),
                    InlineKeyboardButton(style="success", text="Order Status", callback_data="xviews_admin:orders"),
                ]]),
            )
            return

        # Owlet accepted the request but still reports the order as active.
        # Keep the credits reserved until a later provider status confirms cancel.
        if isinstance(fresh, dict):
            await repository.update_x_views_order(
                order_id, status="processing", provider_response=fresh,
            )
        await call.message.edit_text(
            "<b>Cancellation Request Accepted</b>\n\n"
            f"Order: <code>{html.escape(order_id[:8].upper())}</code>\n"
            "Owlet accepted the request, but its status is still active. Noyra will keep checking.\n\n"
            "<b>No credits have been refunded yet.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="← Processing Orders", callback_data="xviews_admin:orders:processing:0")
            ]]),
        )
        return

    if action == "open":
        stats = await repository.get_x_views_admin_analytics(limit=5, offset=0)
        summary = stats["summary"]
        settings = await repository.get_x_views_bonus_settings()
        await call.message.edit_text(
            "<b>𝕏 Boost Panel</b>\n\n"
            f"Orders: <b>{int(summary['orders']):,}</b> · Buyers: <b>{int(summary['buyers']):,}</b>\n"
            f"Views ordered: <b>{int(summary['views_ordered']):,}</b> · Credits spent: <b>{int(summary['credits_charged']):,}</b>\n"
            f"Bonus credits currently available: <b>{int(stats['bonus']['remaining']):,}</b>\n\n"
            f"Regift settings: <b>{settings['credits']:,} credits / {settings['days']} days</b>\n"
            f"Bonus reminders: <b>{'ON' if settings['reminders'] else 'OFF'}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="Likes Analytics", callback_data="xviews_admin:likes_analytics"),
                    InlineKeyboardButton(style="success",  text="Views Analytics", callback_data="xviews_admin:analytics"),
                ],
                [
                    InlineKeyboardButton(style="success",  text="Repost Analytics", callback_data="xviews_admin:repost_analytics"),
                    InlineKeyboardButton(style="success",  text="Bookmarks Analytics", callback_data="xviews_admin:bookmarks_analytics"),
                ],
                [InlineKeyboardButton(style="success",  text="Comment Analytics", callback_data="xviews_admin:comments_analytics")],
                [
                    InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success",  text="Total Orders", callback_data="xviews_admin:orders"),
                ],
                [
                    InlineKeyboardButton(style="success",  text="Regift Everyone", callback_data="xviews_admin:regift"),
                    InlineKeyboardButton(style="success",  text="Bonus Settings", callback_data="xviews_admin:settings"),
                ],
            ]),
        )
        await call.answer()
        return
    if action == "orders" and len(action_parts) == 2:
        await call.message.edit_text(
            "<b>𝕏 Views Orders</b>\n\nSelect order status:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="Processing", callback_data="xviews_admin:orders:processing:0"),
                    InlineKeyboardButton(style="success",  text="Completed", callback_data="xviews_admin:orders:completed:0"),
                ],
                [InlineKeyboardButton(style="success",  text="← Analytics", callback_data="xviews_admin:open")],
            ]),
        )
        await call.answer()
        return
    if action == "orders" and len(action_parts) >= 3:
        order_filter = action_parts[2].strip().lower()
        try:
            orders_page = max(0, int(action_parts[3])) if len(action_parts) > 3 else 0
        except (TypeError, ValueError):
            orders_page = 0
        if order_filter not in {"processing", "completed"}:
            await call.answer("Unknown order category.", show_alert=True)
            return
        await call.answer()
        page_size = 5
        orders = await repository.list_x_views_admin_orders(
            order_filter=order_filter, limit=page_size + 1, offset=orders_page * page_size
        )
        has_next = len(orders) > page_size
        orders = orders[:page_size]
        heading = "Completed" if order_filter == "completed" else "Processing"
        lines = [f"<b>{heading} · Page {orders_page + 1}</b>", ""]
        order_action_rows = []
        for index, order in enumerate(orders, orders_page * page_size + 1):
            display_name = html.escape(str(order.get("display_name") or "Unknown"))
            telegram_id = int(order.get("telegram_id") or 0)
            customer_name = display_name
            raw_status = str(order.get("status") or "unknown")
            delivery_type = str(order.get("delivery_type") or "quick").lower()
            delivery_state = order.get("delivery_state") or {}
            if isinstance(delivery_state, str):
                try:
                    delivery_state = json.loads(delivery_state)
                except (TypeError, ValueError):
                    delivery_state = {}
            remaining_views = delivery_state.get("remaining_views")
            if remaining_views is None and delivery_type == "slow":
                try:
                    remaining_views = max(
                        0,
                        int(order.get("quantity") or 0)
                        - int(delivery_state.get("completed_views") or 0),
                    )
                except (TypeError, ValueError):
                    remaining_views = 0
            if (
                delivery_type == "slow"
                and int(remaining_views or 0) > 0
                and raw_status not in {"cancelled", "canceled", "refunded"}
            ):
                raw_status = "processing"
            status_text = html.escape(raw_status.replace("_", " ").title())
            created_at = order.get("created_at")
            date_value = (created_at + timedelta(hours=1)).strftime("%d %b · %I:%M %p").replace(" · 0", " · ", 1) if hasattr(created_at, "strftime") else str(created_at or "—")
            date_text = html.escape(date_value)
            post_url = html.escape(str(order.get("post_url") or ""), quote=True)
            order_id = html.escape(str(order.get("id") or "")[:8])
            quantity = int(order.get("quantity") or 0)
            credits = int(order.get("credits") or 0)
            lines.append(
                f"<b>{index}.</b> <code>{order_id}</code> · <code>{status_text}</code>\n"
                f"<code>{customer_name}</code> • <code>{quantity:,}</code> views · <code>💳 {credits:,}</code> <code>credits</code>\n"
                f"<code>{date_text}</code> · <a href=\"{post_url}\">Open Tweet</a>"
            )
            lines.append("")
            if (
                order_filter == "processing"
                and str(order.get("provider") or "").lower() == "owlet"
                and str(order.get("provider_order_id") or "").isdigit()
                and raw_status not in {"cancelled", "canceled", "refunded", "failed", "rejected"}
            ):
                order_action_rows.append([
                    InlineKeyboardButton(
                        style="danger",
                        text=f"Cancel {str(order.get('id') or '')[:8].upper()}",
                        callback_data=f"xviews_admin:cancel_confirm:{str(order.get('id') or '')}",
                    )
                ])
        if not orders:
            lines.append("No orders in this section yet.")
        nav = [
            InlineKeyboardButton(style="primary",  text="← Prev", callback_data=f"xviews_admin:orders:{order_filter}:{max(0, orders_page - 1)}") if orders_page > 0 else InlineKeyboardButton(style="primary",  text="← Prev", callback_data=f"xviews_admin:orders:{order_filter}:0"),
            InlineKeyboardButton(style="primary",  text="Next →", callback_data=f"xviews_admin:orders:{order_filter}:{orders_page + 1}") if has_next else InlineKeyboardButton(style="primary",  text="Next →", callback_data=f"xviews_admin:orders:{order_filter}:{orders_page}"),
        ]
        await call.message.edit_text(
            "\n".join(lines).rstrip(),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                *order_action_rows,
                nav,
                [InlineKeyboardButton(style="success",  text="← Order Status", callback_data="xviews_admin:orders")],
            ]),
            disable_web_page_preview=True,
        )
        return

    if action in {"analytics", "analytics_page"}:
        # Refresh provider statuses only when opening analytics, not on every page click.
        if action == "analytics":
            for order in await repository.list_x_views_orders_needing_sync(limit=100):
                provider_order_id = str(order.get("provider_order_id") or "").strip()
                provider = str(order.get("provider") or "").strip().lower()
                if not provider_order_id or provider not in {"rss", "owlet"}:
                    continue
                try:
                    fresh = (
                        await rss_client.order_status(provider_order_id)
                        if provider == "rss"
                        else await owlet_client.order_status(provider_order_id)
                    )
                    if not isinstance(fresh, dict):
                        continue
                    raw_status = str(fresh.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
                    status_aliases = {
                        "complete": "completed", "success": "completed",
                        "successful": "completed", "finished": "completed",
                        "inprogress": "in_progress", "in_process": "processing",
                        "awaiting": "pending", "canceled": "cancelled",
                    }
                    normalized = status_aliases.get(raw_status, raw_status)
                    if normalized in {"completed", "partial", "processing", "pending", "cancelled", "failed", "in_progress"}:
                        await repository.update_x_views_order(
                            str(order["id"]), status=normalized,
                            provider_response=fresh,
                        )
                except (RssError, OwletError):
                    logger.info("[X_VIEWS] Analytics status refresh failed for order %s", str(order.get("id"))[:8], exc_info=True)

        page_size = 5
        stats = await repository.get_x_views_admin_analytics(
            limit=page_size, offset=analytics_page * page_size
        )
        summary, bonus, campaigns = stats["summary"], stats["bonus"], stats["campaign"]
        total_buyers = int(summary["buyers"])
        total_pages = max(1, (total_buyers + page_size - 1) // page_size)
        analytics_page = min(analytics_page, total_pages - 1)

        lines = [
            "<b>X Views Analytics</b>",
            "",
            f"Total orders: <b>{int(summary['orders']):,}</b> • Unique buyers: <b>{total_buyers:,}</b>",
            "",
            f"Views ordered: <b>{int(summary['views_ordered']):,}</b> • Credits spent: <b>{int(summary['credits_charged']):,}</b>",
            "",
            f"Completed: <b>{int(summary['completed']):,}</b> · Processing: <b>{int(summary['pending']):,}</b>",
            "",
            f"Failed/refunded: <b>{int(summary['failed_or_refunded']):,}</b> • <b>Bonus campaigns</b>",
            "",
            f"Campaigns created: <b>{int(campaigns['campaigns']):,}</b> • Recipients awarded: <b>{int(campaigns['total_awarded_users']):,}</b>",
            "",
            f"Bonus credits awarded: <b>{int(bonus['awarded']):,}</b>",
            f"Bonus credits spent on orders: <b>{int(bonus['spent']):,}</b>",
            f"Unused active bonus: <b>{int(bonus['remaining']):,}</b>",
            f"Bonus credits expired: <b>{int(bonus['expired']):,}</b>",
            f"Users with active bonus: <b>{int(bonus['users_with_bonus'] or 0):,}</b>",
            "",
            f"<b>Top X Views Buyers · Page {analytics_page + 1}/{total_pages}</b>",
            "",
        ]
        for index, row in enumerate(stats["buyers"], analytics_page * page_size + 1):
            name = html.escape(str(row.get("display_name") or "Unknown"))
            handle = f" · @{html.escape(str(row['username']))}" if row.get("username") else ""
            lines.append(
                f"{index}. <b>{name}</b>{handle} · TG <code>{int(row['telegram_id'])}</code>\n"
                f"Orders {int(row['orders']):,} · Views {int(row['views']):,} · Credits {int(row['credits']):,}"
            )
            lines.append("")

        navigation = []
        if analytics_page > 0:
            navigation.append(InlineKeyboardButton(style="success",  text="← Prev",
                callback_data=f"xviews_admin:analytics_page:{analytics_page - 1}",
            ))
        if analytics_page < total_pages - 1:
            navigation.append(InlineKeyboardButton(style="success",  text="Next →",
                callback_data=f"xviews_admin:analytics_page:{analytics_page + 1}",
            ))
        keyboard_rows = [navigation] if navigation else []
        keyboard_rows.append([
            InlineKeyboardButton(style="success",  text="← 𝕏 Boost Panel", callback_data="xviews_admin:open")
        ])
        await call.message.edit_text(
            "\n".join(lines).rstrip(),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        )
        await call.answer()
        return
    if action == "settings":
        settings = await repository.get_x_views_bonus_settings()
        await call.message.edit_text(
            "<b>X Views Bonus Settings</b>\n\n"
            f"Regift amount: <b>{settings['credits']:,} credits per user</b>\n"
            f"Expiry: <b>{settings['days']} days</b>\n"
            f"Morning/night reminders: <b>{'ON' if settings['reminders'] else 'OFF'}</b>\n\n"
            "Changes apply to the next Regift Everyone campaign.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Set Bonus Credits", callback_data="xviews_admin:set_credits")],
                [InlineKeyboardButton(style="success",  text="Set Expiry Days", callback_data="xviews_admin:set_days")],
                [InlineKeyboardButton(style="success",  text=f"Reminders: {'ON' if settings['reminders'] else 'OFF'} · Toggle", callback_data="xviews_admin:toggle_reminders")],
                [InlineKeyboardButton(style="success",  text="← 𝕏 Boost Panel", callback_data="xviews_admin:open")],
            ]),
        )
        await call.answer()
        return
    if action == "set_credits":
        _pending_admin_actions[call.from_user.id] = "x_views_bonus_credits"
        await call.message.answer("Send bonus credits per user (1–10,000), or /cancel.")
        await call.answer()
        return
    if action == "set_days":
        _pending_admin_actions[call.from_user.id] = "x_views_bonus_days"
        await call.message.answer("Send bonus expiry days (1–90), or /cancel.")
        await call.answer()
        return
    if action == "toggle_reminders":
        settings = await repository.get_x_views_bonus_settings()
        enabled = not bool(settings["reminders"])
        await repository.set_x_views_bonus_setting("x_views_bonus_reminders", "true" if enabled else "false")
        settings["reminders"] = enabled
        await call.message.edit_text(
            "<b>X Views Bonus Settings</b>\n\n"
            f"Regift amount: <b>{settings['credits']:,} credits per user</b>\n"
            f"Expiry: <b>{settings['days']} days</b>\n"
            f"Morning/night reminders: <b>{'ON' if settings['reminders'] else 'OFF'}</b>\n\n"
            "Changes apply to the next Regift Everyone campaign.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Set Bonus Credits", callback_data="xviews_admin:set_credits")],
                [InlineKeyboardButton(style="success",  text="Set Expiry Days", callback_data="xviews_admin:set_days")],
                [InlineKeyboardButton(style="success",  text=f"Reminders: {'ON' if settings['reminders'] else 'OFF'} · Toggle", callback_data="xviews_admin:toggle_reminders")],
                [InlineKeyboardButton(style="success",  text="← 𝕏 Boost Panel", callback_data="xviews_admin:open")],
            ]),
        )
        await call.answer("Bonus reminders setting updated.")
        return
    if action == "regift":
        settings = await repository.get_x_views_bonus_settings()
        recipients = await repository.count_x_views_bonus_recipients()
        await call.message.edit_text(
            "<b>Confirm X Views Bonus Regift</b>\n\n"
            f"Recipients: <b>{recipients:,}</b> active accounts plus configured Super Admins\n"
            f"Bonus: <b>{settings['credits']:,} credits each</b>\n"
            f"Expiry: <b>{settings['days']} days from award</b>\n\n"
            "Each user receives a separate X Views-only grant. Existing bonus grants keep their own expiry.\n"
            "A notification with Buy 𝕏 Views and My Credits buttons will be sent.\n\n"
            "Confirm to award the campaign.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Confirm & Regift Everyone", callback_data="xviews_admin:regift_confirm")],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="xviews_admin:open")],
            ]),
        )
        await call.answer()
        return
    if action == "regift_confirm":
        settings = await repository.get_x_views_bonus_settings()
        campaign_id = "admin_regift_" + uuid.uuid4().hex
        result = await repository.create_x_views_bonus_campaign(
            campaign_id=campaign_id,
            name="Super Admin X Views Regift",
            credits=settings["credits"],
            duration_days=settings["days"],
            awarded_by=call.from_user.id,
        )
        # Persist the campaign ID so the notification worker can deliver/retry
        # every recipient even if this handler or Railway process exits.
        await repository.set_bot_setting("x_views_admin_regift_pending_campaign", campaign_id)
        await call.message.edit_text(
            "<b>X Views Bonus Regift Created</b>\n\n"
            f"Awarded <b>{result['credits']:,} credits</b> to <b>{result['recipients']:,} users</b>.\n"
            f"Expiry: <b>{result['days']} days</b>.\n\n"
            "Bonus notifications have been queued and will be retried automatically until delivered.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Views Analytics", callback_data="xviews_admin:analytics")],
                [InlineKeyboardButton(style="success",  text="← 𝕏 Boost Panel", callback_data="xviews_admin:open")],
            ]),
        )
        await call.answer("Bonus campaign awarded; notifications queued.")
        return
    service_actions = {
        "likes_analytics": ("likes", "Likes", "likes"),
        "repost_analytics": ("repost", "Repost", "reposts"),
        "bookmarks_analytics": ("bookmarks", "Bookmarks", "bookmarks"),
        "comments_analytics": ("comments", "Comments", "comments"),
    }
    if action in service_actions:
        service, service_name, quantity_label = service_actions[action]
        try:
            analytics_page = max(0, int(action_parts[2])) if len(action_parts) > 2 else 0
        except (TypeError, ValueError):
            analytics_page = 0
        page_size = 5
        stats = await repository.get_x_boost_service_admin_analytics(
            service, limit=page_size, offset=analytics_page * page_size
        )
        summary = stats["summary"]
        total_buyers = int(summary["buyers"])
        total_pages = max(1, (total_buyers + page_size - 1) // page_size)
        analytics_page = min(analytics_page, total_pages - 1)
        lines = [
            f"<b>𝕏 {service_name} Analytics</b>",
            "",
            f"Total orders: <b>{int(summary['orders']):,}</b> • Unique buyers: <b>{total_buyers:,}</b>",
            "",
            f"{service_name} ordered: <b>{int(summary['quantity_ordered']):,}</b> • Credits spent: <b>{int(summary['credits_charged']):,}</b>",
            "",
            f"Completed: <b>{int(summary['completed']):,}</b> · Processing: <b>{int(summary['pending']):,}</b>",
            "",
            f"Failed/refunded: <b>{int(summary['failed_or_refunded']):,}</b>",
            "",
            f"<b>Top 𝕏 {service_name} Buyers · Page {analytics_page + 1}/{total_pages}</b>",
            "",
        ]
        for index, row in enumerate(stats["buyers"], analytics_page * page_size + 1):
            name = html.escape(str(row.get("display_name") or "Unknown"))
            handle = f" · @{html.escape(str(row['username']))}" if row.get("username") else ""
            lines.append(
                f"{index}. <b>{name}</b>{handle} · TG <code>{int(row['telegram_id'])}</code>\n"
                f"Orders {int(row['orders']):,} · {int(row['quantity']):,} {quantity_label} · Credits {int(row['credits']):,}"
            )
            lines.append("")
        if not stats["buyers"]:
            lines.append("No buyers yet.")
        navigation = []
        if analytics_page > 0:
            navigation.append(InlineKeyboardButton(style="success",  text="← Prev",
                callback_data=f"xviews_admin:{action}:{analytics_page - 1}",
            ))
        if analytics_page < total_pages - 1:
            navigation.append(InlineKeyboardButton(style="success",  text="Next →",
                callback_data=f"xviews_admin:{action}:{analytics_page + 1}",
            ))
        keyboard_rows = [navigation] if navigation else []
        keyboard_rows.append([
            InlineKeyboardButton(style="success",  text="← 𝕏 Boost Panel", callback_data="xviews_admin:open")
        ])
        await call.message.edit_text(
            "\n".join(lines).rstrip(),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        )
        await call.answer()
        return
    if action == "followers_analytics":
        await call.answer("Followers analytics is coming soon.", show_alert=True)
        return
    await call.answer("Unknown X Views panel action.", show_alert=True)


async def _show_credit_purchase_whitelist(target) -> None:
    rows = await pool().fetch(
        """SELECT w.telegram_id,w.added_at,tp.display_name,tp.username
           FROM credit_purchase_whitelist w
           LEFT JOIN telegram_profiles tp ON tp.telegram_id=w.telegram_id
           ORDER BY w.added_at DESC LIMIT 20"""
    )
    total = int(await pool().fetchval("SELECT COUNT(*) FROM credit_purchase_whitelist") or 0)
    lines = [
        "<b>Credits Purchase Whitelist</b>",
        "",
        "<b>Special rate:</b> ₦1,000 / 1,000 credits · $0.75 / 1,000 credits",
        f"<b>Whitelisted users:</b> {total:,}",
        "",
    ]
    if not rows:
        lines.append("No users are currently whitelisted.")
    for index, row in enumerate(rows, 1):
        label = str(row["display_name"] or row["username"] or "Noyra user")
        username = f" · @{html.escape(str(row['username']))}" if row["username"] else ""
        lines.append(
            f"{index}. <b>{html.escape(label)}</b>{username}\n"
            f"<code>{int(row['telegram_id'])}</code>"
        )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="Whitelist User", callback_data="credit_whitelist:add"),
            InlineKeyboardButton(style="success",  text="Remove User", callback_data="credit_whitelist:remove"),
        ],
        [InlineKeyboardButton(style="success",  text="← Credits Overview", callback_data="super_report:credits:0")],
    ])
    if isinstance(target, CallbackQuery):
        await target.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await target.answer("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=markup)


@router.callback_query(F.data.startswith("credit_whitelist:"))
async def credit_purchase_whitelist_actions(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    if action == "open":
        await _show_credit_purchase_whitelist(call)
        await call.answer()
        return
    if action in {"add", "remove"}:
        _pending_admin_actions[int(call.from_user.id)] = (
            "credit_whitelist_add" if action == "add" else "credit_whitelist_remove"
        )
        verb = "add to" if action == "add" else "remove from"
        await call.message.answer(
            f"Send the username, Noyra ID or Telegram ID of the user to {verb} the Credits Purchase Whitelist.\n\nSend /cancel to stop."
        )
        await call.answer()
        return
    await call.answer("Unknown whitelist action.", show_alert=True)


@router.callback_query(F.data.startswith("super_report:"))
async def super_admin_report_page(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        _, report, offset_text = call.data.split(":")
        offset = max(0, int(offset_text))
    except (ValueError, TypeError):
        await call.answer("Invalid report page.", show_alert=True)
        return
    if report == "referrals":
        await _show_super_admin_referral_overview(call, offset)
    elif report == "credits":
        await _show_super_admin_credit_overview(call, offset)
    else:
        await call.answer("Unknown report.", show_alert=True)
        return
    await call.answer()


@router.callback_query(F.data.startswith("refcampaign:"))
async def referral_campaign_admin_actions(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    if action == "send":
        async def deliver():
            try:
                result = await referral_campaigns.send_manual_campaign(call.bot)
                await call.bot.send_message(
                    call.from_user.id,
                    "Referral campaign sending finished.\n\n"
                    f"Sent: {result['sent']}\nFailed: {result['failed']}\n"
                    f"Total accounts: {result['total']}",
                )
            except Exception:
                logger.exception("[REFERRAL CAMPAIGN] Manual delivery task failed")
                await call.bot.send_message(call.from_user.id, "Referral campaign sending stopped unexpectedly. Check the service logs.")
        task = asyncio.create_task(deliver(), name=f"manual-referral-campaign-{call.from_user.id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        await call.answer("Manual referral delivery started.")
        return
    if action == "toggle":
        current = await referral_campaigns.get_campaign_settings()
        await referral_campaigns.set_auto_enabled(not bool(current["auto_enabled"]))
        await _show_super_admin_referral_overview(call, 0)
        await call.answer("Automatic daily delivery setting updated.")
        return
    if action == "time":
        _pending_referral_campaign_time.add(call.from_user.id)
        await call.answer()
        await call.message.answer("Send the daily delivery time in HH:MM UTC. Send /cancel to leave it unchanged.")
        return
    if action == "milestone":
        _pending_referral_campaign_milestone.add(call.from_user.id)
        await call.answer()
        await call.message.answer(
            "Send the milestone as: number | reward\n"
            "Example: 10 | 500 credits\n"
            "Send /cancel to leave it unchanged."
        )
        return
    if action == "stats":
        stats = await referral_campaigns.get_campaign_stats()
        settings = await referral_campaigns.get_campaign_settings()
        await call.message.edit_text(
            "<b>Referral Campaign Stats</b>\n\n"
            f"Automatic messages sent: <b>{stats['automatic_sent']:,}</b>\n"
            f"Manual messages sent: <b>{stats['manual_sent']:,}</b>\n"
            f"Failed deliveries: <b>{stats['failed']:,}</b>\n"
            f"Recorded deliveries: <b>{stats['total']:,}</b>\n\n"
            f"Automatic delivery: <b>{'ON' if settings['auto_enabled'] else 'OFF'}</b>\n"
            f"Daily time: <b>{html.escape(str(settings['daily_time']))} UTC</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="← Back to Referrals", callback_data="refcampaign:back")
            ]]),
        )
        await call.answer()
        return
    if action == "back":
        await _show_super_admin_referral_overview(call, 0)
        await call.answer()
        return
    await call.answer("Unknown referral campaign action.", show_alert=True)


def _payment_checkout_text(intent: dict, *, status: str | None = None) -> str:
    expires_at = intent["expires_at"]
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    remaining = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
    minutes, seconds = divmod(remaining, 60)
    expiry_label = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
    amount_value = intent.get("display_amount") or intent.get("expected_amount")
    try:
        amount_text = format(Decimal(str(amount_value)).normalize(), "f")
    except (InvalidOperation, ValueError, TypeError):
        amount_text = str(amount_value)
    token_symbol = str(intent["token_symbol"]).upper()
    amount_label = f"${amount_text} {token_symbol}" if token_symbol in {"USDC", "USDT", "DAI"} else f"{amount_text} {token_symbol}"
    lines = []
    if status:
        lines.extend([status, ""])
    purpose = str(intent.get("purpose") or "credits")
    if purpose == "subscription":
        plan_label = str(intent.get("plan_name") or intent.get("plan_id") or "Subscription")
        plan_label = html.escape(plan_label.replace("_", " ").title())
        checkout_label = f"<code>{plan_label} Subscription · Order Expires in {expiry_label}</code>"
    else:
        checkout_label = f"<code>Credit Purchase · 💳 {int(intent['credits']):,} credits</code>\n<code>Order Expires in {expiry_label}</code>"
    lines.extend(["<code>Crypto Pay</code>", checkout_label])
    bonus = int(intent.get("bonus_credits") or 0)
    if purpose == "credits" and bonus > 0:
        lines.append(f"<b>50% Bonus:</b> <b>+{bonus:,} G•C</b>")
    lines.extend([
        "",
        f"<b>Amount:</b> <code>{html.escape(amount_label)}</code>",
        f"<b>Network:</b> <code>{html.escape(str(intent['network_name']))}</code>",
        "",
        "<b>Deposit Address:</b>",
        f"<code>{html.escape(str(intent['deposit_address']))}</code>",
        "",
        "<code>Send the exact amount to the address above.</code>",
        "<code>After sending, tap I Paid.</code>",
        "<code>Checkout expires in 30 minutes.</code>",
    ])
    return "\n".join(lines)


async def _show_active_payment(
    call: CallbackQuery,
    intent: dict,
    *,
    status: str | None = None,
) -> None:
    processing = str(intent.get("status") or "") in {"verifying", "sweeping"}
    if processing and not status:
        status = "Your payment is already being processed. Noyra will continue handling this order."
    keyboard_rows = []
    if not processing:
        keyboard_rows.append([
            InlineKeyboardButton(style="success",  text="I Paid", callback_data=f"credits:check:{intent['id']}")
        ])
    if not processing and str(intent.get("status") or "") == "pending":
        keyboard_rows.append([
            InlineKeyboardButton(style="success",  text="Cancel", callback_data=f'credits:cancel:{intent["id"]}'),
            InlineKeyboardButton(style="success",  text="Switch method", callback_data=f'credits:switch_crypto:{int(intent["credits"])}'),
        ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="← Back",
            callback_data="credits:open",
        )
    ])
    intent = dict(intent)
    if str(intent.get("purpose") or "credits") == "credits":
        intent["bonus_credits"] = await _credit_purchase_bonus_amount(int(intent.get("credits") or 0))
    await call.message.edit_text(
        _payment_checkout_text(intent, status=status),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
    )


async def _credit_purchase_bonus_amount(credits: int) -> int:
    active = await pool().fetchval(
        """SELECT EXISTS(
             SELECT 1 FROM bot_settings
             WHERE key='credit_purchase_bonus_50_started_at'
               AND NOW() < value::timestamptz + INTERVAL '72 hours'
           )"""
    )
    return calculate_purchase_bonus(credits, 50) if active else 0


def _credit_purchase_promo_text(credits: int, bonus: int = 0) -> str:
    if int(bonus) <= 0:
        return ""
    return (
        f"\n\n<b>50% Credit Bonus: +{int(bonus):,} G•C</b>"
        f"\n<b>Total after purchase:</b> {int(credits) + int(bonus):,} credits"
    )


def _payment_method_keyboard_rows(
    methods: list[dict], credits: int, *, subscription_plan_id: str | None = None
) -> list[list[InlineKeyboardButton]]:
    """Keep USDC methods in the left column and USDT methods in the right."""
    network_order = {"ETH": 0, "BNB": 1, "ARB": 2, "POL": 3, "BASE": 3}
    token_order = {"USDC": 0, "USDT": 1}

    def sort_key(method: dict) -> tuple[int, int, str]:
        token = str(method.get("token_symbol") or "").strip().upper()
        label = _payment_method_button_label(method)
        network_code = label.rsplit(" • ", 1)[-1]
        return (token_order.get(token, 2), network_order.get(network_code, 99), label)

    ordered = sorted(methods, key=sort_key)
    token_groups: dict[str, list[dict]] = {}
    for method in ordered:
        token = str(method.get("token_symbol") or "").strip().upper()
        token_groups.setdefault(token, []).append(method)

    left = token_groups.pop("USDC", [])
    right = token_groups.pop("USDT", [])
    remaining = [method for group in token_groups.values() for method in group]
    rows: list[list[InlineKeyboardButton]] = []
    for index in range(max(len(left), len(right))):
        pair = ([left[index]] if index < len(left) else []) + ([right[index]] if index < len(right) else [])
        rows.append([
            InlineKeyboardButton(style="success",  
                text=_payment_method_button_label(method),
                callback_data=(
                    f"subscribe:method:{subscription_plan_id}:{method['id']}"
                    if subscription_plan_id is not None
                    else f"credits:method:{credits}:{method['id']}"
                ),
            )
            for method in pair
        ])
    for index in range(0, len(remaining), 2):
        rows.append([
            InlineKeyboardButton(style="success",  
                text=_payment_method_button_label(method),
                callback_data=(
                    f"subscribe:method:{subscription_plan_id}:{method['id']}"
                    if subscription_plan_id is not None
                    else f"credits:method:{credits}:{method['id']}"
                ),
            )
            for method in remaining[index:index + 2]
        ])
    return rows


def _payment_method_button_label(method: dict) -> str:
    token = str(method.get("token_symbol") or "").strip().upper()
    network = str(method.get("network_name") or "").strip().lower()
    if "arbitrum" in network:
        network_code = "ARB"
    elif network in {"ethereum", "ethereum mainnet", "eth", "ethereum (eth)"} or "ethereum" in network:
        network_code = "ETH"
    elif "bnb" in network or "binance" in network:
        network_code = "BNB"
    elif "polygon" in network:
        network_code = "POL"
    elif network == "base" or network.startswith("base "):
        network_code = "BASE"
    else:
        network_code = network.upper()
    return f"{token} • {network_code}"


async def _show_crypto_payment_methods(
    call: CallbackQuery,
    credits: int,
    *,
    resume_active: bool = True,
) -> None:
    if resume_active:
        active_intent = await payment_service.get_active_intent(call.from_user.id)
        if active_intent:
            await _show_active_payment(call, active_intent)
            return
    methods = await payment_service.list_methods(enabled_only=True)
    if not methods:
        await call.answer("No crypto payment networks are currently available.", show_alert=True)
        return
    rows = _payment_method_keyboard_rows(methods, credits)
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data=f"credits:methods:{credits}")])
    bonus = await _credit_purchase_bonus_amount(credits)
    promo_text = (
        _credit_purchase_promo_text(credits, bonus)
        .replace("<b>", "")
        .replace("</b>", "")
    )
    checkout_message = (
        "Crypto Pay — Choose Network\n\n"
        f"Purchase: 💳 {credits:,} credits"
        + promo_text
    )
    await call.message.edit_text(
        f"<code>{html.escape(checkout_message)}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def _show_payment_methods(call: CallbackQuery, credits: int, *, resume_active: bool = True) -> None:
    if resume_active:
        active_intent = await payment_service.get_active_intent(call.from_user.id)
        if active_intent:
            await _show_active_payment(call, active_intent)
            return
    bonus = await _credit_purchase_bonus_amount(credits)
    await call.message.edit_text(
        f"<code>Choose payment method</code>\n\n<code>Purchase: 💳 {credits:,} credits</code>"
        + _credit_purchase_promo_text(credits, bonus),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Naira Pay", callback_data=f"credits:naira:{credits}"),
                InlineKeyboardButton(style="success",  text="Crypto Pay", callback_data=f"credits:crypto:{credits}"),
            ],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:open")],
        ]),
    )


@router.callback_query(F.data.startswith("credits:switch_crypto:"))
async def credits_switch_crypto_method(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        credits = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid credit amount.", show_alert=True)
        return
    if not 1 <= credits <= 100_000_000:
        await call.answer("Invalid credit amount.", show_alert=True)
        return
    try:
        # A method switch must release the current Crypto Pay checkout first.
        # cancel_intent checks the old deposit wallet on-chain and refuses to
        # close it if funds exist, a payment record exists, or processing began.
        active_intent = await payment_service.get_active_intent(call.from_user.id)
        if active_intent:
            if str(active_intent.get("purpose") or "credits") != "credits":
                await call.answer(
                    "Your active checkout is for a subscription. Finish or cancel it separately.",
                    show_alert=True,
                )
                return
            await payment_service.cancel_intent(
                call.from_user.id, str(active_intent["id"])
            )

        await call.answer("Checkout closed. Choose another network.")
        await _show_crypto_payment_methods(call, credits, resume_active=False)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
    except Exception:
        logger.exception(
            "[PAYMENT CHECKOUT] Could not switch Crypto Pay method for Telegram ID %s",
            call.from_user.id,
        )
        await call.answer(
            "Couldn't safely close the existing checkout. It remains unchanged; please try again.",
            show_alert=True,
        )


@router.callback_query(F.data.startswith("credits:crypto:"))
async def credits_choose_crypto(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        credits = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid credit amount.", show_alert=True)
        return
    if not 1 <= credits <= 100_000_000:
        await call.answer("Invalid credit amount.", show_alert=True)
        return

    # Acknowledge the callback before database work so Telegram never leaves
    # the button spinning while the methods list is loaded.
    await call.answer("Loading crypto networks…")
    try:
        await _show_crypto_payment_methods(call, credits)
    except Exception:
        logger.exception(
            "[PAYMENT CHECKOUT] Could not load crypto networks for Telegram ID %s",
            call.from_user.id,
        )
        await call.message.edit_text(
            "<b>Couldn't load crypto networks.</b>\n\n"
            "Please try again. Your credits and payment records were not changed.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Try Again", callback_data=f"credits:crypto:{credits}")],
                [InlineKeyboardButton(style="success",  text="← Back to Credits", callback_data="credits:open")],
            ]),
        )

@router.callback_query(F.data.startswith("paystack:close:") | F.data.startswith("paystack:switch:"))
async def paystack_close_checkout(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    switch_method = call.data.startswith("paystack:switch:")
    reference = call.data.rsplit(":", 1)[-1]
    try:
        checkout = await paystack_service.close_checkout(call.from_user.id, reference)
    except PaystackError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Naira checkout close failed for Telegram ID %s", call.from_user.id)
        await call.answer("Could not close this checkout. Please try again.", show_alert=True)
        return
    if str(checkout.get("status") or "") == "paid":
        await call.answer("This payment has already been completed.", show_alert=True)
        return
    await call.answer("Checkout closed.")
    if switch_method and str(checkout.get("purpose") or "credits") != "subscription":
        await _show_payment_methods(call, int(checkout.get("credits") or 0), resume_active=False)
        return
    if switch_method and str(checkout.get("purpose") or "credits") == "subscription":
        plan_id = str(checkout.get("plan_id") or "")
        plan = next((p for p in await subscriptions.list_plans() if str(p["id"]) == plan_id), None)
        if plan:
            is_admin = await role_for(call.from_user.id) == "admin"
            price_text = format(Decimal(str(plan["price_usd"])).normalize(), "f")
            plan_details = (
                f"{html.escape(str(plan['name']))}\n"
                f"Price: ${price_text}\n"
                + (
                    "Generation: Unlimited while active\n"
                    if is_admin
                    else f"Daily Credits: 💳 {int(plan['daily_allowance']):,} Credits\n"
                )
                + f"Duration: {int(plan['duration_days'])} days"
            )
            await call.message.edit_text(
                f"<code>{plan_details}</code>\n\n"
                + "<code>Choose how you want to pay:</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(style="success",  text="Naira Pay", callback_data=f"subscribe:naira:{plan_id}"),
                        InlineKeyboardButton(style="success",  text="Crypto Pay", callback_data=f"subscribe:crypto:{plan_id}"),
                    ],
                    [InlineKeyboardButton(style="success",  text="← Back", callback_data="subscribe:open")],
                ]),
            )
            return
        await call.message.edit_text(
            "<b>Subscription checkout closed.</b>\n\nChoose a subscription plan to continue.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="View Subscription Plans", callback_data="subscribe:open"),
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            ]]),
        )
        return
    if str(checkout.get("purpose") or "credits") == "subscription":
        plan_id = str(checkout.get("plan_id") or "")
        buttons = [[InlineKeyboardButton(style="success",  text="Choose Subscription Plan", callback_data=f"subscribe:plan:{plan_id}")]] if plan_id else [[InlineKeyboardButton(style="success",  text="View Subscription Plans", callback_data="subscribe:open")]]
        buttons.append([InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open")])
        message = (
            "<b>Subscription checkout closed.</b>\n\n"
            "The unpaid checkout is no longer active in Noyra. If you already transferred, the payment can still be verified against its original subscription order."
        )
    else:
        credits = int(checkout.get("credits") or 0)
        buttons = [[
            InlineKeyboardButton(style="success",  text="Change Method", callback_data=f"credits:methods:{credits}"),
            InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
        ]]
        message = (
            "<b>Naira checkout closed.</b>\n\n"
            "The unpaid Order is closed..\n\n"
            "If you already transferred, the payment can still be verified against its original order."
        )
    await call.message.edit_text(message, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), disable_web_page_preview=True)


@router.callback_query(F.data.startswith("credits:naira:"))
async def credits_choose_naira(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        credits = int(call.data.rsplit(":", 1)[-1])
        if not 1 <= credits <= 100_000_000:
            raise ValueError
    except ValueError:
        await call.answer("Invalid credit amount.", show_alert=True)
        return
    try:
        checkout = await paystack_service.create_credit_checkout(call.from_user.id, credits)
    except (PaystackError, ValueError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    bonus = await _credit_purchase_bonus_amount(credits)
    if checkout.get("checkout_type") == "hosted":
        promo_text = (
            _credit_purchase_promo_text(credits, bonus)
            .replace("<b>", "")
            .replace("</b>", "")
        )
        checkout_message = (
            "Naira Pay\n\n"
            f"Credit Purchase · 💳 {credits:,} credits\n\n"
            f"Amount: ₦{int(checkout['amount_ngn']):,}\n\n"
            "Your secure Paystack checkout is ready.\n\n"
            "Tap the button below to complete your payment securely."
            + promo_text
        )
        checkout_text = f"<code>{html.escape(checkout_message)}</code>"
        checkout_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Complete Payment", url=checkout["authorization_url"])],
            [
                InlineKeyboardButton(style="success",  text="Change Method", callback_data=f"paystack:switch:{checkout['reference']}"),
                InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"paystack:close:{checkout['reference']}"),
            ],
        ])
    else:
        checkout_text = (
            "<code>Naira Pay</code>\n"
            f"<code>Credit Purchase · 💳 {credits:,} credits</code>\n\n"
            f"<b>Amount:</b> <code>₦{int(checkout['amount_ngn']):,}</code>\n\n"
            f"<b>Bank:</b> <code>{html.escape(checkout['bank_name'])}</code>\n"
            f"<b>Account name:</b> <code>{html.escape(checkout['account_name'])}</code>\n"
            f"<b>Account number:</b> <code>{html.escape(checkout['account_number'])}</code>\n\n"
            f"<b>Expires:</b> <code>{checkout['account_expires_at'].strftime('%d %b %Y, %H:%M UTC')}</code>\n"
            "<code>Do not transfer after expiry.</code>"
            + _credit_purchase_promo_text(credits, bonus)
        )
        checkout_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Change Method", callback_data=f"paystack:switch:{checkout['reference']}"),
            InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"paystack:close:{checkout['reference']}"),
        ]])
    await call.message.edit_text(
        checkout_text,
        parse_mode=ParseMode.HTML,
        reply_markup=checkout_keyboard,
        disable_web_page_preview=True,
    )
    await paystack_service.attach_checkout_message(
        checkout["reference"], call.message.chat.id, call.message.message_id
    )
    await call.answer()




def _feedback_prompt_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Drop Feedback", callback_data="feedback:drop"),
        InlineKeyboardButton(style="success",  text="Not now", callback_data="feedback:skip"),
    ]])


def _feedback_reward_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
    ]])

def _feedback_review_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Send", callback_data="feedback:send"),
        InlineKeyboardButton(style="success",  text="Not now", callback_data="feedback:cancel"),
    ]])


def _feedback_prompt_text() -> str:
    return (
        "<b>Help us improve Noyra AI!</b>\n\n"
        "Share your honest feedback about your experience with Noyra. "
        "Tell us what works, what needs improvement, or what you would like us to add.\n\n"
        "<b>Your reward:</b>\n"
        "250 Reply Credits\n"
        "50 X Views Credits"
    )


async def feedback_prompt_worker(bot) -> None:
    """Send feedback reminders daily at 10:00 UTC until users opt out or submit."""
    while True:
        try:
            recipients = await repository.list_feedback_prompt_recipients(limit=500)
            for telegram_id in recipients:
                if not await repository.claim_feedback_prompt(telegram_id):
                    continue
                try:
                    await bot.send_message(
                        chat_id=telegram_id,
                        text=_feedback_prompt_text(),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_feedback_prompt_keyboard(),
                    )
                except Exception:
                    logger.info(
                        "[FEEDBACK] Prompt delivery failed for Telegram ID %s",
                        telegram_id, exc_info=True,
                    )
                    await repository.release_feedback_prompt_claim(telegram_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[FEEDBACK] Prompt worker iteration failed")
        await asyncio.sleep(60)


def _x_link_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Yes", callback_data="xlink:yes"),
        InlineKeyboardButton(style="primary",  text="Edit", callback_data="xlink:edit"),
    ]])


_X_LINK_SETUP_TEXT = (
    "<b>Set up your Noyra AI persona</b>\n\n"
    "Send your X username to link your account."
)


async def _show_x_link_setup(message: Message, telegram_id: int | None = None) -> None:
    prompt = await message.answer(
        _X_LINK_SETUP_TEXT,
        parse_mode=ParseMode.HTML,
    )
    await x_identity.save_setup_prompt(
        int(telegram_id or message.from_user.id),
        int(prompt.chat.id),
        int(prompt.message_id),
    )


class XIdentityGateMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery) and not str(event.data or "").startswith(("xlink:", "service_feedback:")):
            telegram_id = int(event.from_user.id)
            role, verified = await _role_for_with_verification(telegram_id)
            if role in {"user", "admin"} and not verified:
                await event.answer("Link your X account to continue.", show_alert=True)
                if event.message:
                    await _show_x_link_setup(event.message)
                return None
        return await handler(event, data)


@router.callback_query(F.data == "xlink:send")
async def x_link_send(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    role = await role_for(telegram_id)
    if role not in {"user", "admin"}:
        await call.answer("This setup is only available to Noyra user accounts.", show_alert=True)
        return
    # Acknowledge Telegram immediately; do not make the user tap again
    # while the database records the pending username-input state.
    await call.answer("Send your X username in this chat.")
    await x_identity.begin_username_input(
        telegram_id, int(call.message.chat.id), int(call.message.message_id)
    )


@router.callback_query(F.data == "xlink:edit")
async def x_link_edit(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    if await role_for(telegram_id) not in {"user", "admin"}:
        await call.answer("This setup is only available to Noyra user accounts.", show_alert=True)
        return
    await x_identity.clear_pending_username(telegram_id)
    await call.answer("You can enter a different X username.")
    await call.message.edit_text(
        _X_LINK_SETUP_TEXT,
        parse_mode=ParseMode.HTML,
    )
    await x_identity.save_setup_prompt(
        telegram_id, int(call.message.chat.id), int(call.message.message_id)
    )


@router.callback_query(F.data == "xlink:yes")
async def x_link_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    role = await role_for(telegram_id)
    if role not in {"user", "admin"}:
        await call.answer("This setup is only available to Noyra user accounts.", show_alert=True)
        return
    username = await x_identity.claim_pending_username(telegram_id)
    if not username:
        await call.answer("Please enter your X username again.", show_alert=True)
        return
    try:
        await call.message.edit_text(
            "Checking your X profile... please wait.",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.exception("[X_IDENTITY] Could not show profile-check status for %s", telegram_id)
    try:
        profile = await x_identity.fetch_x_profile(username)
        subscriber = await x_identity.has_active_subscription(telegram_id)
        duplicate_ids = await x_identity.save_link(telegram_id, profile, subscriber=subscriber)
    except ValueError as exc:
        await x_identity.clear_pending_username(telegram_id)
        await call.message.edit_text(
            f"{html.escape(str(exc))}\n\n{_X_LINK_SETUP_TEXT}",
            parse_mode=ParseMode.HTML,
        )
        await x_identity.save_setup_prompt(
            telegram_id, int(call.message.chat.id), int(call.message.message_id)
        )
        return
    except Exception:
        logger.exception("[X_IDENTITY] X profile linking failed for Telegram ID %s", telegram_id)
        await x_identity.clear_pending_username(telegram_id)
        await call.message.edit_text(
            "I couldn't check your X profile right now. Please try linking again shortly.\n\n"
            + _X_LINK_SETUP_TEXT,
            parse_mode=ParseMode.HTML,
        )
        await x_identity.save_setup_prompt(
            telegram_id, int(call.message.chat.id), int(call.message.message_id)
        )
        return

    telegram_username = (
        f"@{html.escape(str(call.from_user.username))}"
        if call.from_user.username else "Not set"
    )
    duplicate_note = (
        "\n\n<b>Same X account already linked to:</b> "
        + ", ".join(f"<code>{value}</code>" for value in duplicate_ids)
        if duplicate_ids else ""
    )
    admin_notice = (
        "<b>New Noyra X account linked</b>\n\n"
        f"<b>Name:</b> {html.escape(_display_name_from_user(call.from_user))}\n"
        f"<b>Telegram:</b> {telegram_username}\n"
        f"<b>Telegram ID:</b> <code>{telegram_id}</code>\n"
        f"<b>X account:</b> <a href=\"https://x.com/{html.escape(profile['x_username'], quote=True)}\">@{html.escape(profile['x_username'])}</a>\n"
        f"<b>X user ID:</b> <code>{html.escape(profile['x_user_id'])}</code>\n"
        f"<b>Active subscription:</b> {'Yes' if subscriber else 'No'}"
        f"{duplicate_note}"
    )
    for admin_id in sorted(get_settings().super_admin_ids):
        try:
            await call.bot.send_message(
                int(admin_id), admin_notice,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("[X_IDENTITY] Could not notify Super Admin %s about Telegram ID %s", admin_id, telegram_id)

    if role == "admin":
        await _render_admin_home(
            call,
            role=role,
            welcome_name=_display_name_from_user(call.from_user),
        )
    else:
        body = await _user_dashboard_text(
            telegram_id, _display_name_from_user(call.from_user)
        )
        keyboard = await _creator_home_keyboard(telegram_id)
        await call.message.edit_text(
            body,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )


@router.message(Command("gastestcredit", ignore_case=True))
async def gas_test_credit_command(message: Message, command: CommandObject):
    """Hidden Super Admin command for funding only the caller's testnet USD Gas balance."""
    settings = get_settings()
    telegram_id = int(message.from_user.id) if message.from_user else 0
    if not telegram_id or telegram_id not in settings.super_admin_ids:
        await message.answer("Super Admin access is required.")
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Use this private command in your chat with Noyra.")
        return
    # Super Admin can test while the user-facing Gas Testnet switch is OFF.
    # Never allow this test-credit command to run outside testnet mode.
    if not settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY:
        await message.answer("Test credits are locked. Switch Gas to testnet-only mode first.")
        return
    try:
        raw_amount = str(command.args or "").strip()
        amount = normalize_usd(raw_amount)
        if amount > Decimal("1000"):
            raise GasError("A test credit grant cannot exceed $1,000.")
        balance = await gas_service.grant_test_credit(telegram_id, amount)
    except GasError as exc:
        await message.answer(
            f"{html.escape(str(exc))}\n\nUsage: <code>/gastestcredit 10</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    except Exception:
        logger.exception("[GAS TEST CREDIT] Grant failed for Super Admin %s", telegram_id)
        await message.answer("The test credit could not be added. No balance change was confirmed.")
        return
    await message.answer(
        "<b>Test USD Gas credited</b>\n\n"
        f"Added: <code>${amount:,.2f}</code>\n"
        f"Available USD Gas: <code>${balance:,.2f}</code>\n\n"
        "This is an audited test-only adjustment. It is not a real deposit.",
        parse_mode=ParseMode.HTML,
    )


@router.message(CommandStart())
async def start_command(message: Message, command: CommandObject):
    """Open the correct Noyra home screen and process first-time referral links."""
    user = message.from_user
    if not user:
        return
    if int(user.id) in _pending_feedback or int(user.id) in _pending_feedback_drafts:
        _pending_feedback.discard(int(user.id))
        _pending_feedback_drafts.pop(int(user.id), None)
        _pending_feedback_messages.pop(int(user.id), None)
        try:
            await repository.dismiss_feedback_prompt(int(user.id))
        except Exception:
            logger.exception("[FEEDBACK] Could not opt out while cancelling pending feedback for %s", user.id)

    # Check the permanent block fingerprint before writing a Telegram profile.
    # A deleted account must stay untouched until a Super Admin approves recovery.
    if int(user.id) not in get_settings().super_admin_ids and await is_blocked_user(int(user.id)):
        display_name = _display_name_from_user(user)
        username = getattr(user, "username", None)
        try:
            recovery = await request_blocked_user_recovery(
                int(user.id), display_name, username
            )
        except Exception:
            logger.exception("[RECOVERY] Could not create request for Telegram ID %s", user.id)
            await message.answer(
                "Your account is still restricted. We couldn't submit the recovery request right now. "
                "Please try /start again shortly."
            )
            return

        if not recovery.get("ok"):
            await message.answer(
                "Your Noyra account is still restricted. Please contact support if you need help."
            )
            return

        if recovery.get("created"):
            request_id = int(recovery["id"])
            safe_name = html.escape(display_name)
            clean_username = str(username or "").strip().lstrip("@")
            username_text = f"@{html.escape(clean_username)}" if clean_username else "Not available"
            admin_text = (
                "<b>NOYRA AI — ACCOUNT RECOVERY REQUEST</b>\n\n"
                f"Request ID: <code>{request_id}</code>\n"
                f"Name: <b>{safe_name}</b>\n"
                f"Username: <b>{username_text}</b>\n"
                f"Telegram ID: <code>{int(user.id)}</code>\n\n"
                "This user previously blocked the bot and their account data was permanently cleared. "
                "Approval only lifts the restriction; the user must create a new account."
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Approve",
                    callback_data=f"blocked_recovery:approve:{request_id}",
                ),
                InlineKeyboardButton(style="danger",  text="Reject",
                    callback_data=f"blocked_recovery:reject:{request_id}",
                ),
            ]])
            for admin_id in sorted(get_settings().super_admin_ids):
                try:
                    await message.bot.send_message(
                        int(admin_id), admin_text, parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
                except Exception:
                    logger.exception(
                        "[RECOVERY] Could not notify Super Admin %s for request %s",
                        admin_id, request_id,
                    )

        if recovery.get("created"):
            await message.answer(
                "Your recovery request has been sent to Support. Please wait for an update."
            )
        else:
            await message.answer(
                "Your recovery request is already with Support. Please wait for an update."
            )
        return

    await _remember_user(user)
    role = await role_for(user.id)
    if role not in {"user", "admin", "super_admin"}:
        await message.answer("Your Noyra account is unavailable. Please contact support if you think this is a mistake.")
        return

    # Deep-link payloads are handled before the normal dashboard route.
    # Reader invitations are one-time, user-bound tokens; never let them fall
    # through to the dashboard or allow a different Telegram account to claim them.
    payload = str(command.args or "").strip()
    if payload.startswith("reader_"):
        token = payload[len("reader_"):].strip()
        if not token:
            await message.answer("This Raid Reader invitation link is invalid. Ask the Super Admin for a new invitation.")
            return
        try:
            accepted = await repository.consume_raid_reader_invite(token, int(user.id))
        except Exception:
            logger.exception("[RAID READER INVITE] Could not validate invitation for Telegram ID %s", user.id)
            await message.answer("I couldn't verify this Raid Reader invitation right now. Please try again shortly.")
            return
        if not accepted:
            await message.answer("This Raid Reader invitation is invalid, expired, already used, or belongs to another Telegram account. Ask the Super Admin for a new invitation.")
            return
        _pending_reader_logins[int(user.id)] = {
            "stage": "choose_mode",
            "invited": True,
            "owner_telegram_id": int(user.id),
        }
        await message.answer(
            "<b>Raid Reader Invitation Accepted</b>\n\n"
            "Connect your own Telegram account to Noyra. Your reader will be linked "
            "to your Noyra account, and generated replies will use your persona and credits.\n\n"
            "Choose how you want to connect:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="Phone Number Login", callback_data="raid_reader:self_phone"),
                    InlineKeyboardButton(style="success",  text="QR Code Login", callback_data="raid_reader:self_qr"),
                ],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")],
            ]),
        )
        logger.info("[RAID READER INVITE] Accepted invitation for Telegram ID %s", user.id)
        return

    # Referral payloads use /start ref_<telegram_id>. Invalid or self-referrals
    # are ignored; onboarding remains idempotent for existing accounts.
    referrer_id = None
    if payload.startswith("ref_"):
        try:
            candidate = int(payload[4:])
            if candidate > 0 and candidate != int(user.id):
                referrer_id = candidate
        except (TypeError, ValueError):
            logger.info("[START] Ignoring invalid referral payload from Telegram ID %s", user.id)

    try:
        onboarding = await repository.register_user_onboarding(
            int(user.id), referrer_telegram_id=referrer_id
        )
        if onboarding.get("is_new"):
            logger.info(
                "[START] Registered Telegram ID %s; referral=%s; signup bonus=%s",
                user.id, onboarding.get("referrer_telegram_id"),
                onboarding.get("signup_bonus", 0),
            )
            try:
                await _notify_super_admin_new_signup(
                    bot=message.bot, user=user, onboarding=onboarding
                )
            except Exception:
                logger.exception("[SIGNUP] New-user Super Admin alert failed for Telegram ID %s", user.id)

            if onboarding.get("referrer_telegram_id"):
                try:
                    await _notify_referral_signup(
                        bot=message.bot, user=user, onboarding=onboarding
                    )
                except Exception:
                    logger.exception("[REFERRAL] Signup notification flow failed for Telegram ID %s", user.id)
    except Exception:
        # A referral/onboarding write must never prevent a user from opening
        # their dashboard.
        logger.exception("[START] Onboarding registration failed for Telegram ID %s", user.id)

    if role in {"user", "admin"} and not await x_identity.get_linked_account(int(user.id)):
        await _show_x_link_setup(message)
        return

    display_name = _display_name_from_user(user)
    if role == "user":
        body = await _user_dashboard_text(user.id, display_name)
        keyboard = await _creator_home_keyboard(user.id)
    else:
        await _render_admin_home(message, role=role, welcome_name=display_name)
        return

    await message.answer(
        body,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


@router.callback_query(F.data == "feedback:drop")
async def feedback_drop(call: CallbackQuery):
    if await role_for(call.from_user.id) != "user":
        await call.answer("Feedback rewards are available to user accounts.", show_alert=True)
        return
    telegram_id = int(call.from_user.id)
    _pending_feedback.add(telegram_id)
    _pending_feedback_messages[telegram_id] = (
        int(call.message.chat.id), int(call.message.message_id)
    )
    await call.message.edit_text(
        "<b>Drop your feedback</b>\n\n"
        "Write your honest feedback about Noyra AI and send it here. "
        "Your reward will be credited after your feedback is received by our team.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="feedback:cancel"),
            InlineKeyboardButton(style="success",  text="Not now", callback_data="feedback:cancel")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "feedback:send")
async def feedback_send(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    feedback_text = _pending_feedback_drafts.get(telegram_id)
    if not feedback_text:
        await call.answer("There is no feedback waiting to be sent.", show_alert=True)
        return
    submission_id = await repository.create_feedback_submission(
        telegram_id,
        display_name=_display_name_from_user(call.from_user),
        username=getattr(call.from_user, "username", None),
        feedback_text=feedback_text,
    )
    if submission_id is None:
        _pending_feedback_drafts.pop(telegram_id, None)
        _pending_feedback_messages.pop(telegram_id, None)
        await call.answer("Feedback was already submitted and rewarded.", show_alert=True)
        return
    username = (
        "@" + html.escape(str(call.from_user.username))
        if getattr(call.from_user, "username", None) else "Not set"
    )
    admin_text = (
        "<b>NEW NOYRA USER FEEDBACK</b>\n\n"
        f"<b>Submission:</b> <code>#{submission_id}</code>\n"
        f"<b>Name:</b> {html.escape(_display_name_from_user(call.from_user))}\n"
        f"<b>Username:</b> {username}\n"
        f"<b>Telegram ID:</b> <code>{telegram_id}</code>\n\n"
        "<b>Feedback:</b>\n"
        f"{html.escape(feedback_text)}"
    )
    delivered_to_admin = False
    for admin_id in sorted(get_settings().super_admin_ids):
        try:
            await call.bot.send_message(
                chat_id=int(admin_id), text=admin_text,
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            )
            delivered_to_admin = True
        except Exception:
            logger.exception(
                "[FEEDBACK] Could not deliver submission %s to Super Admin %s",
                submission_id, admin_id,
            )
    if not delivered_to_admin:
        await call.answer("Could not deliver feedback. Please try Send again.", show_alert=True)
        return
    try:
        await repository.reward_feedback_submission(submission_id)
    except Exception:
        logger.exception("[FEEDBACK] Reward failed for submission %s", submission_id)
        await call.answer(
            "Your feedback reached the Super Admin, but the reward is pending. Please try Send again.",
            show_alert=True,
        )
        return
    _pending_feedback_drafts.pop(telegram_id, None)
    _pending_feedback.discard(telegram_id)
    _pending_feedback_messages.pop(telegram_id, None)
    await call.message.edit_text(
        "🎉 <b>Your feedback reward is here.</b>\n\n"
        "250 Credits to generate replies.\n\n"
        "50 Credits to buy Views on your tweets.\n\n"
        "Thanks for your using Noyra AI.",
        parse_mode=ParseMode.HTML,
        reply_markup=_feedback_reward_keyboard(),
    )
    await call.answer("Feedback delivered. Your rewards have been credited.")


@router.callback_query(F.data.in_({"feedback:skip", "feedback:cancel"}))
async def feedback_skip_or_cancel(call: CallbackQuery):
    _pending_feedback.discard(int(call.from_user.id))
    _pending_feedback_drafts.pop(int(call.from_user.id), None)
    _pending_feedback_messages.pop(int(call.from_user.id), None)
    try:
        await repository.dismiss_feedback_prompt(int(call.from_user.id))
    except Exception:
        logger.exception("[FEEDBACK] Could not opt out of feedback reminders for %s", call.from_user.id)
    role = await role_for(call.from_user.id)
    if role == "user":
        await call.message.edit_text(
            await _user_dashboard_text(call.from_user.id, _display_name_from_user(call.from_user)),
            parse_mode=ParseMode.HTML,
            reply_markup=await _creator_home_keyboard(call.from_user.id),
            disable_web_page_preview=True,
        )
    else:
        await call.message.edit_text(
            "Feedback cancelled. You can return to your dashboard.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open")
            ]]),
        )
    await call.answer("No credits were awarded.")


async def _feedback_archive_content(page: int = 0):
    page_size = 1
    rows, total = await repository.get_feedback_submissions_page(limit=page_size, offset=0)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    if page:
        rows, total = await repository.get_feedback_submissions_page(
            limit=page_size, offset=page * page_size
        )
    if not rows:
        body = "Noyra Feedback Archive\n\nNo feedback submissions yet."
    else:
        row = rows[0]
        username = "@" + str(row.get("username") or "") if row.get("username") else "Not set"
        created_at = row.get("created_at")
        created_label = (
            created_at.strftime("%d %b %Y, %H:%M UTC")
            if created_at and hasattr(created_at, "strftime") else "Unknown"
        )
        rewarded = "Rewarded" if row.get("rewarded_at") else "Reward pending"
        body = (
            "Noyra Feedback Archive\n\n"
            f"Submission: #{int(row['id'])} ({page + 1}/{total})\n"
            f"Name: {str(row.get('display_name') or 'Unknown')}\n"
            f"Username: {username}\n"
            f"Telegram ID: {int(row['telegram_id'])}\n"
            f"Date: {created_label}\n"
            f"Status: {rewarded}\n\n"
            "Feedback:\n"
            f"{str(row.get('feedback_text') or '')}"
        )
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(style="success",  text="Prev", callback_data=f"feedback_admin:page:{page - 1}"))
    if page + 1 < total_pages:
        buttons.append(InlineKeyboardButton(style="success",  text="Next", callback_data=f"feedback_admin:page:{page + 1}"))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
    return body, keyboard, total


@router.message(Command("viewfeedbacks", ignore_case=True))
async def view_feedbacks_command(message: Message):
    if int(message.from_user.id) not in get_settings().super_admin_ids:
        await message.answer("Super Admin access is required.")
        return
    if message.chat.type != "private":
        await message.answer("Use /viewfeedbacks in your private chat with Noyra.")
        return
    body, keyboard, _ = await _feedback_archive_content(0)
    await message.answer(body, reply_markup=keyboard, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("feedback_admin:page:"))
async def feedback_admin_page(call: CallbackQuery):
    if int(call.from_user.id) not in get_settings().super_admin_ids:
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        page = max(0, int(str(call.data).split(":")[2]))
    except (IndexError, TypeError, ValueError):
        await call.answer("Invalid feedback page.", show_alert=True)
        return
    body, keyboard, _ = await _feedback_archive_content(page)
    await call.message.edit_text(
        body, parse_mode=ParseMode.HTML, reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await call.answer()


@router.callback_query(F.data.startswith("blocked_recovery:"))
async def blocked_user_recovery_review(call: CallbackQuery):
    """Allow only configured Super Admins to approve or reject recovery requests."""
    if int(call.from_user.id) not in get_settings().super_admin_ids:
        await call.answer("Only Super Admins can review recovery requests.", show_alert=True)
        return

    parts = str(call.data or "").split(":")
    if len(parts) != 3 or parts[1] not in {"approve", "reject"}:
        await call.answer("Invalid recovery action.", show_alert=True)
        return
    try:
        request_id = int(parts[2])
    except (TypeError, ValueError):
        await call.answer("Invalid recovery request.", show_alert=True)
        return

    approve = parts[1] == "approve"
    try:
        result = await review_blocked_user_recovery(
            call.bot, request_id, int(call.from_user.id), approve=approve
        )
    except Exception:
        logger.exception(
            "[RECOVERY] Review failed request_id=%s admin_id=%s",
            request_id, call.from_user.id,
        )
        await call.answer("Review failed. No decision was recorded.", show_alert=True)
        return

    if not result.get("ok"):
        reason = result.get("reason")
        message = (
            "This request has already been reviewed."
            if reason == "already_reviewed"
            else "Recovery request not found."
        )
        await call.answer(message, show_alert=True)
        return

    status = "APPROVED" if approve else "REJECTED"
    reviewed_text = (
        f"<b>NOYRA AI — RECOVERY REQUEST {status}</b>\n\n"
        f"Request ID: <code>{request_id}</code>\n"
        f"Name: <b>{html.escape(result.get('display_name') or 'Unknown')}</b>\n"
        f"Telegram ID: <code>{int(result['telegram_id'])}</code>\n"
        f"Reviewed by: <code>{int(call.from_user.id)}</code>"
    )
    try:
        if call.message:
            await call.message.edit_text(reviewed_text, parse_mode=ParseMode.HTML)
    except Exception:
        logger.info("[RECOVERY] Could not update review message %s", request_id, exc_info=True)
    await call.answer(f"Recovery request {status.lower()}.")


@router.message(Command("credits", ignore_case=True))
async def credits_command(message: Message):
    role = await role_for(message.from_user.id)
    if role == "super_admin":
        await _show_super_admin_credit_overview(message, 0)
        return
    if role not in {"user", "admin"}:
        await message.answer("Credits are available from standard user accounts.")
        return
    await _show_credits(message, message.from_user.id)


@router.message(Command("purchase"))
async def purchase_command(message: Message):
    if await role_for(message.from_user.id) not in {"user", "admin"}:
        await message.answer("Purchases are available from standard user accounts.")
        return
    await _show_credits(message, message.from_user.id)


@router.message(Command("clear_naira_account"))
async def clear_all_naira_accounts_command(message: Message):
    """Super Admin command to clear every user's saved Naira virtual account."""
    telegram_id = int(message.from_user.id)
    if telegram_id not in get_settings().super_admin_ids:
        await message.answer("This command is only available to the Super Admin.")
        return
    try:
        cleared = await volboo_service.clear_all_accounts()
    except Exception:
        logger.exception("[VOLBOO] Global Naira account reset failed")
        await message.answer("The global Naira account reset failed. No success was reported.")
        return
    await message.answer(
        f"Global Naira account reset completed.\n\n"
        f"Saved account mappings cleared: <b>{cleared:,}</b>\n"
        "All users can now request a fresh Naira Pay account.\n\n"
        "Credits, purchase history, and payment event records were preserved.",
        parse_mode=ParseMode.HTML,
    )

async def _send_referral_details(target, telegram_id: int) -> None:
    me = await target.bot.get_me()
    username = str(me.username or "").strip()
    if not username:
        await target.answer("Noyra's referral link is temporarily unavailable. Please try again.")
        return
    role = await role_for(telegram_id)
    if role not in {"user", "admin", "super_admin"}:
        await target.answer("Referral links are not available for this account.")
        return
    link = f"https://t.me/{username}?start=ref_{int(telegram_id)}"
    stats = await repository.get_referral_stats(telegram_id)
    if role == "admin":
        rewards = (
            "• Your referral earns 100 bonus credits immediately after joining.\n"
            "• You earn 25% of every successful credit purchase they make."
        )
    elif role == "super_admin":
        rewards = "• Your referral earns 100 bonus credits immediately after joining.\n• No purchase commission applies to Super Admin referral links."
    else:
        rewards = (
            "• 50 credits for every new user who joins through your link.\n"
            "• 5% of every successful credit purchase they make, permanently."
        )
    body = (
        "<b>Your Noyra Referral Link</b>\n\n"
        f"<code>{html.escape(link)}</code>\n\n"
        "<b>Referral rewards</b>\n"
        f"{rewards}\n\n"
        f"<b>Your referrals:</b> {stats['referrals']}\n"
        f"<b>Referral credits earned:</b> {stats['rewards']:,}\n\n"
        "Share your link with people who would genuinely use Noyra."
    )
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(
            body, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")
            ]]),
        )
    else:
        await target.answer(body, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@router.message(Command("referral", ignore_case=True))
async def referral_command(message: Message):
    role = await role_for(message.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await message.answer("Referral links are not available for this account.")
        return
    await _send_referral_details(message, message.from_user.id)


@router.message(Command("referrals", ignore_case=True))
async def referrals_overview_command(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("This report is available to Super Admins only.")
        return
    await _show_super_admin_referral_overview(message, 0)


@router.callback_query(F.data == "referral:open")
async def referral_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Referral links are not available for this account.", show_alert=True)
        return
    await _send_referral_details(call, call.from_user.id)
    await call.answer()



@router.callback_query(F.data == "user_plans:open")
async def user_plans_open(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Plans are available to user accounts.", show_alert=True)
        return

    if role == "super_admin":
        body = (
            "<b>My Plans</b>\n\n"
            "<b>Current access:</b> Super Admin\n"
            "<b>Status:</b> Active\n"
            "<b>Subscription:</b> Not required"
        )
        rows = [[InlineKeyboardButton(style="success",  text="Purchase Credits", callback_data="credits:open")]]
    else:
        active = await subscriptions.get_subscription(call.from_user.id)
        if active:
            allowance = "Unlimited generation while active" if role == "admin" else f"{int(active.get('daily_allowance') or 0):,} daily credits"
            body = (
                "<b>My Plans</b>\n\n"
                f"<b>Current plan:</b> {html.escape(str(active['plan_name']))}\n"
                "<b>Status:</b> Active\n"
                f"<b>Daily allowance:</b> {allowance}\n"
                f"<b>Started:</b> {active['starts_at'].strftime('%d %b %Y, %H:%M UTC')}\n"
                f"<b>Expires:</b> {active['expires_at'].strftime('%d %b %Y, %H:%M UTC')}"
            )
            rows = [[
                InlineKeyboardButton(style="success",  text="Change Plan", callback_data="subscribe:open"),
                InlineKeyboardButton(style="success",  text="Purchase Credits", callback_data="credits:open"),
            ]]
        else:
            body = "<b>My Plans</b>\n\nYou don't have an active subscription right now.\nChoose a plan to unlock your subscription benefits."
            rows = [[
                InlineKeyboardButton(style="success",  text="Browse Plans", callback_data="subscribe:open"),
                InlineKeyboardButton(style="success",  text="Purchase Credits", callback_data="credits:open"),
            ]]
    rows.append([InlineKeyboardButton(style="success",  text="← Back to Dashboard", callback_data="user_dashboard:open")])
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()

@router.callback_query(F.data == "subscribe:open")
async def subscribe_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("Subscriptions are available to user accounts.", show_alert=True)
        return
    plans = await subscriptions.list_plans()
    rows = []
    for plan in plans:
        if bool(plan.get("is_custom")):
            continue
        price = format(Decimal(str(plan["price_usd"])).normalize(), "f")
        rows.append([InlineKeyboardButton(style="success", 
            text=f"{plan['name']} · ${price}",
            callback_data=f"subscribe:plan:{plan['id']}",
        )])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")])
    active = await subscriptions.get_subscription(call.from_user.id)
    role = await role_for(call.from_user.id)
    if role == "admin":
        message_text = (
            "Noyra AI Subscriptions\n\n"
            "Admins receive unlimited generation while their subscription is active. "
            "Without an active subscription, Admins retain 100 daily credits."
        )
    else:
        message_text = (
            "Noyra AI Subscriptions\n\n"
            "Get 400 daily credits with any subscription plan."
        )
    if active:
        message_text += (
            f"\n\nCurrent plan: {html.escape(str(active['plan_name']))}"
            f"\nExpires: {active['expires_at'].strftime('%d %b %Y, %H:%M UTC')}"
        )
    await call.message.edit_text(
        f"<code>{message_text}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()

@router.callback_query(F.data.startswith("subscribe:plan:"))
async def subscribe_plan(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("Subscriptions are available to user accounts.", show_alert=True)
        return
    plan_id = call.data.rsplit(":", 1)[-1]
    plan = next((p for p in await subscriptions.list_plans() if str(p["id"]) == plan_id), None)
    if not plan:
        await call.answer("That plan is no longer available.", show_alert=True)
        return
    is_admin = await role_for(call.from_user.id) == "admin"
    price_text = format(Decimal(str(plan["price_usd"])).normalize(), "f")
    plan_details = (
        f"{html.escape(str(plan['name']))}\n"
        f"Price: ${price_text}\n"
        + (
            "Generation: Unlimited while active\n"
            if is_admin
            else f"Daily Credits: 💳 {int(plan['daily_allowance']):,} Credits\n"
        )
        + f"Duration: {int(plan['duration_days'])} days"
    )
    await call.message.edit_text(
        f"<code>{plan_details}</code>\n\n"
        + "<code>Choose how you want to pay:</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Naira Pay", callback_data=f"subscribe:naira:{plan_id}"),
                InlineKeyboardButton(style="success",  text="Crypto Pay", callback_data=f"subscribe:crypto:{plan_id}"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="subscribe:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("subscribe:naira:"))
async def subscribe_naira(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("Subscriptions are available to user accounts.", show_alert=True)
        return
    plan_id = call.data.rsplit(":", 1)[-1]
    try:
        checkout = await paystack_service.create_subscription_checkout(call.from_user.id, plan_id)
    except (PaystackError, ValueError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    if checkout.get("checkout_type") == "hosted":
        checkout_text = (
            "<code>Naira Pay</code>\n"
            f"<code>{html.escape(checkout['plan_name'])} Subscription</code>\n\n"
            f"<b>Amount:</b> <code>₦{int(checkout['amount_ngn']):,}</code> · <b>Duration:</b> <code>{int(checkout['duration_days'])} days</code>\n\n"
            "Your secure Paystack checkout is ready. Tap below to complete your payment."
        )
        checkout_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Complete Payment", url=checkout["authorization_url"])],
            [
                InlineKeyboardButton(style="success",  text="Change Method", callback_data=f"paystack:switch:{checkout['reference']}"),
                InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"paystack:close:{checkout['reference']}"),
            ],
        ])
    else:
        checkout_text = (
            "<code>Naira Pay</code>\n"
            f"<code>{html.escape(checkout['plan_name'])} Subscription</code>\n\n"
            f"<b>Amount:</b> <code>₦{int(checkout['amount_ngn']):,}</code> · <b>Duration:</b> <code>{int(checkout['duration_days'])} days</code>\n\n"
            f"<b>Bank:</b> <code>{html.escape(checkout['bank_name'])}</code>\n"
            f"<b>Account name:</b> <code>{html.escape(checkout['account_name'])}</code>\n"
            f"<b>Account number:</b> <code>{html.escape(checkout['account_number'])}</code>\n\n"
            f"<b>Amount:</b> <code>₦{int(checkout['amount_ngn']):,}</code>\n\n"
            f"<b>Expires:</b> <code>{checkout['account_expires_at'].strftime('%d %b %Y, %H:%M UTC')}</code>\n"
            "<code>Do not transfer after expiry.</code>"
        )
        checkout_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Change Method", callback_data=f"paystack:switch:{checkout['reference']}"),
            InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"paystack:close:{checkout['reference']}"),
        ]])
    await call.message.edit_text(
        checkout_text,
        parse_mode=ParseMode.HTML,
        reply_markup=checkout_keyboard,
        disable_web_page_preview=True,
    )
    await paystack_service.attach_checkout_message(
        checkout["reference"], call.message.chat.id, call.message.message_id
    )
    await call.answer()




@router.callback_query(F.data.startswith("subscribe:crypto:"))
async def subscribe_crypto(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("Subscriptions are available to user accounts.", show_alert=True)
        return
    plan_id = call.data.rsplit(":", 1)[-1]
    plan = next((p for p in await subscriptions.list_plans() if str(p["id"]) == plan_id), None)
    if not plan:
        await call.answer("That plan is no longer available.", show_alert=True)
        return
    methods = await payment_service.list_methods(enabled_only=True)
    if not methods:
        await call.answer("No crypto payment networks are currently available.", show_alert=True)
        return
    rows = _payment_method_keyboard_rows(methods, 0, subscription_plan_id=plan_id)
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data=f"subscribe:plan:{plan_id}")])
    await call.message.edit_text(
        f"<b>{html.escape(str(plan['name']))} subscription · Crypto Pay</b>\n"
        f"Price: <b>${format(Decimal(str(plan['price_usd'])).normalize(), 'f')}</b>\n\n"
        "Choose a payment network:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("subscribe:method:"))
async def subscribe_method(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("Subscriptions are available to user accounts.", show_alert=True)
        return
    try:
        _, _, plan_id, method_id = call.data.split(":")
        intent = await payment_service.create_subscription_intent(
            call.from_user.id, plan_id, int(method_id)
        )
    except (ValueError, PaymentError) as exc:
        await call.answer(str(exc) or "Could not create checkout.", show_alert=True)
        return
    method = intent["method"]
    address = html.escape(str(intent["deposit_address"]))
    amount = html.escape(str(intent["display_amount"]))
    symbol = html.escape(str(method["token_symbol"]))
    network = html.escape(str(method["network_name"]))
    checkout = (
        "<code>Crypto Pay</code>\n"
        f"<code>{html.escape(str(intent['plan_name']))} Subscription</code>\n\n"
        f"<b>Amount:</b> <code>{amount} {symbol}</code>\n"
        f"<b>Network:</b> <code>{network}</code>\n\n"
        "<b>Deposit Address:</b>\n"
        f"<code>{address}</code>\n\n"
        "<code>Send the exact amount to the address above.</code>\n"
        "<code>After sending, tap I Paid.</code>\n"
        "<code>Checkout expires in 30 minutes.</code>"
    )
    await call.message.edit_text(
        checkout, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="I Paid", callback_data=f"credits:check:{intent['id']}")],
            [InlineKeyboardButton(style="success",  text="Cancel / Back", callback_data=f"subscribe:cancel:{intent['id']}")],
        ]),
        disable_web_page_preview=True,
    )
    await call.answer()

@router.callback_query(F.data.startswith("subscribe:cancel:"))
async def subscribe_cancel_checkout(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    intent_id = call.data.rsplit(":", 1)[-1]
    try:
        await payment_service.cancel_intent(call.from_user.id, intent_id)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Subscription checkout cancellation failed for Telegram ID %s", call.from_user.id)
        await call.answer("Could not close this checkout safely. Please try again.", show_alert=True)
        return
    await call.answer("Subscription checkout closed.")
    await call.message.edit_text(
        "<b>Subscription checkout closed.</b>\n\n"
        "No subscription payment was detected. You can choose a plan again whenever you're ready.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="I Already Sent Funds", callback_data=f"credits:check:{intent_id}")],
            [
                InlineKeyboardButton(style="success",  text="View Subscription Plans", callback_data="subscribe:open"),
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            ],
        ]),
    )


@router.callback_query(F.data.startswith("reply_admin:subscription:"))
async def admin_subscription_action(call: CallbackQuery):
    viewer_role = await role_for(call.from_user.id)
    if viewer_role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    try:
        _, _, action, target_text = call.data.split(":")
        target_id = int(target_text)
    except (ValueError, TypeError):
        await call.answer("Invalid subscription action.", show_alert=True)
        return
    target_user = await repository.find_user_account(str(target_id))
    if not target_user or str(dict(target_user).get("role") or "user").lower() not in {"user", "admin"}:
        await call.answer("Subscriptions can only be managed for users and Admins.", show_alert=True)
        return
    if action == "whitelist":
        if viewer_role != "super_admin":
            await call.answer("Whitelist controls are reserved for Super Admin.", show_alert=True)
            return
        current = bool(await pool().fetchval(
            "SELECT enabled FROM subscription_whitelist WHERE telegram_id=$1", target_id
        ))
        await subscriptions.set_whitelist(target_id, not current, call.from_user.id)
        notice = "Insider access enabled." if not current else "Insider access removed."
    elif action in {"3m", "6m", "1y", "standard_1m", "standard_3m", "standard_6m"}:
        # Admin profile buttons may intentionally grant legacy insider plans
        # (3m/6m/1y), which are hidden from the public subscription catalogue.
        # Resolve the selected ID directly instead of searching list_plans().
        plan = await subscriptions.get_plan(action)
        if not plan:
            await call.answer("Plan not found or inactive. Refresh the user profile and try again.", show_alert=True)
            return
        granted = await subscriptions.activate_subscription(target_id, action, admin_id=call.from_user.id)
        await _notify_plan_change(
            call.bot, target_id=target_id, event="granted",
            plan_name=str(granted["plan_name"]), expires_at=granted["expires_at"],
            actor_id=call.from_user.id,
        )
        notice = f"{plan['name']} subscription activated or extended."
    elif action == "remove":
        previous = await subscriptions.get_subscription(target_id)
        removed = await subscriptions.cancel_granted_subscription(
            target_id, admin_id=call.from_user.id, allow_any=viewer_role == "super_admin"
        )
        if not removed:
            await call.answer("No subscription granted by you is active for this account.", show_alert=True)
            return
        await _notify_plan_change(
            call.bot, target_id=target_id, event="removed",
            plan_name=str(previous["plan_name"] if previous else "Subscription"),
            actor_id=call.from_user.id,
        )
        notice = "Granted subscription removed."
    else:
        await call.answer("Unknown action.", show_alert=True)
        return
    user = await repository.find_user_account(str(target_id))
    if user:
        await _render_user_profile(call, dict(user), viewer_role=viewer_role)
    await call.answer(notice)

@router.message(Command("generate_test_acc"))
async def super_admin_generate_volboo_test_account(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Super Admin access is required.")
        return
    if message.chat.type != "private":
        await message.answer("Use /generate_test_acc in your private chat with Noyra.")
        return
    await message.answer("Generating a fresh Volboo test account...")
    try:
        account = await volboo_service.create_test_account(message.from_user.id)
    except (VolbooError, Exception) as exc:
        logger.exception("[VOLBOO] Super Admin test account generation failed")
        await message.answer(f"Volboo test account failed: {html.escape(str(exc))[:500]}")
        return
    await message.answer(
        "<b>Volboo Test Account Generated</b>\n\n"
        f"Account name: <b>{html.escape(account['account_name'] or 'Not returned by Volboo')}</b>\n"
        f"Account number: <code>{html.escape(account['account_number'])}</code>\n"
        f"Bank: <b>{html.escape(account['bank_name'])}</b>\n"
        f"Reference: <code>{html.escape(account['client_reference'])}</code>\n\n"
        "<b>Volboo request diagnostics</b>\n"
        f"Submitted first name: <code>{html.escape(account['submitted_fname'])}</code>\n"
        f"Submitted last name: <code>{html.escape(account['submitted_lname'])}</code>\n"
        f"API request reference: <code>{html.escape(account['request_ref'])}</code>\n"
        f"API status: <code>{html.escape(account['response_status'])}</code>\n\n"
        "This test account is not linked to a Noyra user and will not credit anyone.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("grant_subscription"))
async def grant_custom_subscription(message: Message):
    viewer_role = await role_for(message.from_user.id)
    if viewer_role not in {"admin", "super_admin"}:
        await message.answer("Admin access is required.")
        return
    parts = (message.text or "").split()
    if len(parts) not in {3, 4} or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Use: /grant_subscription TELEGRAM_ID DAYS [PRICE_USD]")
        return
    target_id, days = int(parts[1]), int(parts[2])
    target_user = await repository.find_user_account(str(target_id))
    if not target_user or str(dict(target_user).get("role") or "user").lower() not in {"user", "admin"}:
        await message.answer("Subscriptions can only be granted to users and Admins.")
        return
    price = parts[3] if len(parts) == 4 else "0"
    try:
        sub = await subscriptions.activate_subscription(
            target_id, None, admin_id=message.from_user.id,
            duration_days=days, price_usd=price,
        )
    except (ValueError, Exception) as exc:
        await message.answer(f"Could not activate subscription: {html.escape(str(exc))}")
        return
    await _notify_plan_change(
        message.bot, target_id=target_id, event="granted",
        plan_name=str(sub["plan_name"]), expires_at=sub["expires_at"],
        actor_id=message.from_user.id,
    )
    await message.answer(
        f"Custom subscription activated for <code>{target_id}</code>.\n"
        f"Plan: <b>{html.escape(str(sub['plan_name']))}</b>\n"
        f"Expires: <b>{sub['expires_at'].strftime('%d %b %Y, %H:%M UTC')}</b>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("set_subscription_plan"))
async def set_subscription_plan(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    parts = (message.text or "").partition(" ")[2].split("|")
    if len(parts) != 4:
        await message.answer("Use: /set_subscription_plan ID | Name | Days | Price_USD")
        return
    plan_id, name, days_text, price = [part.strip() for part in parts]
    try:
        await subscriptions.set_custom_plan(plan_id, name, int(days_text), price)
    except Exception as exc:
        await message.answer(f"Could not save plan: {html.escape(str(exc))}")
        return
    await message.answer(f"Custom plan <b>{html.escape(name)}</b> saved.", parse_mode=ParseMode.HTML)

@router.message(Command("subscription_prompt_send"))
async def super_admin_subscription_prompt_send(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    await message.answer("Sending the subscription prompt to eligible Free users and Admins...")
    result = await subscriptions.send_subscription_prompt_broadcast(message.bot)
    await message.answer(
        "<b>Subscription prompt broadcast finished</b>\n\n"
        f"Sent: <b>{result['sent']}</b>\n"
        f"Skipped: <b>{result['skipped']}</b>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("sendcomeback", ignore_case=True))
async def super_admin_send_comeback(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return

    await message.answer(
        "Sending comeback notifications to users inactive for at least 3 days..."
    )
    try:
        result = await send_comeback_broadcast(message.bot)
    except Exception:
        logger.exception("[NOTIFICATIONS] Manual comeback broadcast failed")
        await message.answer(
            "The comeback broadcast could not be completed. Check the service logs."
        )
        return

    await message.answer(
        "<b>Comeback broadcast finished</b>\n\n"
        f"Sent: <b>{int(result.get('sent', 0))}</b>\n"
        f"Failed: <b>{int(result.get('failed', 0))}</b>\n"
        f"Skipped: <b>{int(result.get('skipped', 0))}</b>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("ad_create"))
async def admin_ad_create(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    raw = (message.text or "").partition(" ")[2]
    parts = raw.split("|", 1)
    if len(parts) != 2 or not all(x.strip() for x in parts):
        await message.answer("Use: /ad_create Campaign title | Advertisement message")
        return
    campaign_id = await subscriptions.create_ad_campaign(parts[0], parts[1], message.from_user.id)
    await message.answer(
        f"Ad campaign <code>#{campaign_id}</code> created inactive.\n"
        f"Activate it with /ad_toggle {campaign_id} on.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("ads"))
async def admin_ads_list(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    rows = await pool().fetch(
        "SELECT id,title,active,cooldown_hours FROM ad_campaigns ORDER BY id DESC LIMIT 30"
    )
    if not rows:
        await message.answer("No ad campaigns have been created yet.")
        return
    lines = ["<b>Noyra Ad Campaigns</b>"]
    for row in rows:
        status = "Active" if row["active"] else "Inactive"
        lines.append(
            f"\n#{int(row['id'])} · <b>{html.escape(str(row['title']))}</b>"
            f"\nStatus: {status} · Cooldown: {int(row['cooldown_hours'])}h"
        )
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)

@router.message(Command("ad_edit"))
async def admin_ad_edit(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    raw = (message.text or "").partition(" ")[2]
    parts = raw.split("|", 2)
    if len(parts) != 3 or not parts[0].strip().isdigit():
        await message.answer("Use: /ad_edit ID | New title | New advertisement message")
        return
    campaign_id, title, body = int(parts[0].strip()), parts[1].strip(), parts[2].strip()
    if not title or not body or len(body) > 3500:
        await message.answer("Add a title and a message under 3,500 characters.")
        return
    status = await pool().execute(
        "UPDATE ad_campaigns SET title=$2,message=$3,updated_at=NOW() WHERE id=$1",
        campaign_id, title, body
    )
    await message.answer("Campaign updated." if status.endswith("1") else "Campaign not found.")

@router.message(Command("ad_toggle"))
async def admin_ad_toggle(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Admin access is required.")
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in {"on", "off"}:
        await message.answer("Use: /ad_toggle CAMPAIGN_ID on|off")
        return
    changed = await subscriptions.set_ad_campaign_active(int(parts[1]), parts[2].lower() == "on")
    await message.answer("Campaign updated." if changed else "Campaign not found.")

@router.callback_query(F.data == "credits:open")
async def credits_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    await _show_credits(call, call.from_user.id)
    await call.answer()


@router.callback_query(F.data == "credits:amounts")
async def credits_amounts(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>How many credits would you like to buy?</code>\n\n<code>Choose a suggested amount or select Custom.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="100", callback_data="credits:package:100"),
                InlineKeyboardButton(style="success",  text="500", callback_data="credits:package:500"),
            ],
            [
                InlineKeyboardButton(style="success",  text="1,000", callback_data="credits:package:1000"),
                InlineKeyboardButton(style="success",  text="Custom", callback_data="credits:custom"),
            ],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:purchase_cancel")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("credits:methods:"))
async def credits_methods_back(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        credits = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid credit package.", show_alert=True)
        return
    if not 1 <= credits <= 100_000_000:
        await call.answer("Invalid credit package.", show_alert=True)
        return
    await _show_payment_methods(call, credits, resume_active=False)
    await call.answer()


@router.callback_query(F.data.startswith("credits:package:"))
async def credits_package(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        credits = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid package.", show_alert=True)
        return
    if credits not in {100, 500, 1000}:
        await call.answer("Invalid package.", show_alert=True)
        return
    await _show_payment_methods(call, credits)
    await call.answer()


@router.callback_query(F.data == "credits:custom")
async def credits_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    _pending_credit_purchases.add(call.from_user.id)
    _pending_credit_purchase_messages[call.from_user.id] = {
        "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<b>Enter your custom credit amount</b>\n\nSend a whole number from 1 to 100,000,000.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:purchase_cancel")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "credits:purchase_cancel")
async def credits_purchase_cancel(call: CallbackQuery):
    _pending_credit_purchases.discard(call.from_user.id)
    _pending_credit_purchase_messages.pop(call.from_user.id, None)
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    await _show_credits(call, call.from_user.id)
    await call.answer("Purchase cancelled.")


@router.callback_query(F.data.startswith("credits:method:"))
async def credits_method(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return

    # Acknowledge immediately; wallet generation and checkout setup may need
    # several database operations before the checkout message can be rendered.
    await call.answer("Preparing your checkout…")
    credits = 0
    try:
        try:
            _, credits_text, method_text = call.data.split(":")[1:]
            credits, method_id = int(credits_text), int(method_text)
        except (ValueError, TypeError):
            raise PaymentError("Invalid payment method selection.")

        if not 1 <= credits <= 100_000_000:
            raise PaymentError("Choose a valid credit amount.")

        methods = await payment_service.list_methods(enabled_only=True)
        method = next((item for item in methods if int(item["id"]) == method_id), None)
        if not method:
            raise PaymentError("That payment method is unavailable.")

        active_intent = await payment_service.get_active_intent(call.from_user.id)
        if active_intent:
            if str(active_intent.get("purpose") or "credits") != "credits":
                raise PaymentError(
                    "You have an active subscription checkout. Cancel or finish it before starting a credit purchase."
                )
            active_method_id = int(active_intent.get("payment_method_id") or 0)
            if active_method_id == method_id:
                await _show_active_payment(
                    call, active_intent,
                    status="Your existing payment checkout is ready. No duplicate order was created.",
                )
                return
            if str(active_intent.get("status") or "") != "pending":
                raise PaymentError(
                    "Your current payment is already processing. It cannot be switched safely."
                )
            # Close the old network only after checking its deposit balance.
            # If funds are present or the RPC is unavailable, cancellation fails safely.
            await payment_service.cancel_intent(call.from_user.id, str(active_intent["id"]))

        intent = await payment_service.create_intent(call.from_user.id, credits, method_id)
        method = intent["method"]
        checkout_intent = {
            **intent,
            "network_name": method["network_name"],
            "token_symbol": method["token_symbol"],
            "explorer_url": method["explorer_url"],
            "bonus_credits": await _credit_purchase_bonus_amount(credits),
        }
        await call.message.edit_text(
            _payment_checkout_text(checkout_intent),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="I Paid", callback_data=f"credits:check:{intent['id']}")],
                [
                    InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"credits:cancel:{intent['id']}"),
                    InlineKeyboardButton(style="success",  text="Switch method", callback_data=f"credits:switch_crypto:{credits}"),
                ],
                [InlineKeyboardButton(style="success",  text="← Back", callback_data="credits:open")],
            ]),
        )
    except (ValueError, PaymentError) as exc:
        logger.info(
            "[PAYMENT CHECKOUT] Selection rejected for Telegram ID %s: %s",
            call.from_user.id, str(exc),
        )
        await call.message.edit_text(
            "<b>Couldn't create this checkout.</b>\n"
            f"{html.escape(str(exc) or 'Please choose another payment method.')}\n\n"
            "Your credits and existing payment records were not changed.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Choose Payment Method", callback_data=(f"credits:crypto:{credits}" if credits else "credits:open"))],
                [InlineKeyboardButton(style="success",  text="← Back to Credits", callback_data="credits:open")],
            ]),
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception(
            "[PAYMENT CHECKOUT] Unexpected method-selection failure for Telegram ID %s",
            call.from_user.id,
        )
        await call.message.edit_text(
            "<b>Checkout couldn't be prepared.</b>\n\n"
            "A temporary system error interrupted this request. No credits were deducted. "
            "Please try again shortly or contact Support if it continues.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Try Crypto Pay Again", callback_data=(f"credits:crypto:{credits}" if credits else "credits:open"))],
                [InlineKeyboardButton(style="success",  text="← Back to Credits", callback_data="credits:open")],
            ]),
            disable_web_page_preview=True,
        )

def _payment_retry_keyboard(intent_id: str, credits: int | None = None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(style="success",  text="I Paid", callback_data=f"credits:check:{intent_id}")]]
    if credits is not None:
        rows.append([
            InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"credits:cancel:{intent_id}"),
            InlineKeyboardButton(style="success",  text="Switch method", callback_data=f"credits:switch_crypto:{int(credits)}"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _payment_success_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        ],
    ])


@router.callback_query(F.data.startswith("credits:cancel_all:"))
async def credits_cancel_all_orders(call: CallbackQuery):
    """Handle old Cancel All buttons safely as a single-current-order cancel."""
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This option is for user accounts.", show_alert=True)
        return

    try:
        credits = int(call.data.rsplit(":", 1)[-1])
        if not 1 <= credits <= 100_000_000:
            raise ValueError
    except ValueError:
        await call.answer("Invalid credit package.", show_alert=True)
        return

    active_intent = await payment_service.get_active_intent(call.from_user.id)
    if not active_intent or str(active_intent.get("purpose") or "credits") != "credits":
        await call.answer("There is no active Crypto Pay checkout to cancel.", show_alert=True)
        return

    intent_id = str(active_intent["id"])
    try:
        cancelled = await payment_service.cancel_intent(call.from_user.id, intent_id)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Single Crypto Pay checkout cancellation failed for Telegram ID %s", call.from_user.id)
        await call.answer("Could not cancel this checkout. Please try again.", show_alert=True)
        return

    await call.answer("Checkout cancelled.")
    await call.message.edit_text(
        "<b>Checkout closed.</b>\n\n"
        "This order is closed. If you already paid, tap <b>I PAID</b> to verify it.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="I PAID", callback_data=f'credits:check:{cancelled["id"]}')],
            [
                InlineKeyboardButton(style="success",  text="Change Method", callback_data=f'credits:switch_crypto:{int(cancelled["credits"])}'),
                InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            ],
            [InlineKeyboardButton(style="success",  text="Home", callback_data="user_dashboard:open")],
        ]),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("credits:cancel:"))
async def credits_cancel_order(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return

    intent_id = call.data.rsplit(":", 1)[-1]
    try:
        cancelled = await payment_service.cancel_intent(call.from_user.id, intent_id)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Payment order cancellation failed for Telegram ID %s", call.from_user.id)
        await call.answer("Could not cancel this order. Please try again.", show_alert=True)
        return

    await call.answer("Order cancelled.")
    await call.message.edit_text(
        "<b>Checkout closed.</b>\n\n"
        "This order is closed. If you already paid, tap <b>I PAID</b> to verify it.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="I PAID", callback_data=f'credits:check:{cancelled["id"]}')],
            [
                InlineKeyboardButton(style="success",  text="Change Method", callback_data=f'credits:switch_crypto:{int(cancelled["credits"])}'),
                InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            ],
            [InlineKeyboardButton(style="success",  text="Home", callback_data="user_dashboard:open")],
        ]),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("credits:check:"))
async def credits_check_payment(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return

    intent_id = call.data.rsplit(":", 1)[-1]
    intent = await payment_service.get_intent(call.from_user.id, intent_id)
    if not intent:
        await call.answer("This payment request could not be found.", show_alert=True)
        return
    retry_keyboard = _payment_retry_keyboard(
        intent_id,
        None if str(intent.get("purpose") or "credits") == "subscription"
        else int(intent.get("credits") or 0),
    )

    intent = dict(intent)
    if str(intent.get("purpose") or "credits") == "credits":
        intent["bonus_credits"] = await _credit_purchase_bonus_amount(int(intent.get("credits") or 0))
    checkout_details = _payment_checkout_text(intent)
    await call.answer()
    await call.message.edit_text(
        "<b>Checking payment…</b>\nPlease wait while Noyra checks the network.",
        parse_mode=ParseMode.HTML,
        reply_markup=retry_keyboard,
    )

    try:
        result = await payment_service.check_payment(call.from_user.id, intent_id)
    except PaymentError as exc:
        logger.info("Payment check not confirmed for Telegram ID %s: %s", call.from_user.id, exc)
        await call.message.edit_text(
            "<b>Payment not confirmed yet.</b>\nWait a minute, then try again.\n\n"
            f"{checkout_details}",
            parse_mode=ParseMode.HTML,
            reply_markup=retry_keyboard,
            disable_web_page_preview=True,
        )
        return
    except Exception:
        logger.exception("Automatic payment check failed for Telegram ID %s", call.from_user.id)
        await call.message.edit_text(
            "<b>Couldn't check payment.</b>\nWait a minute and retry.\n\n"
            f"{checkout_details}",
            parse_mode=ParseMode.HTML,
            reply_markup=retry_keyboard,
            disable_web_page_preview=True,
        )
        return

    if result.get("already_paid") or result.get("sweep_tx_hash"):
        amount = html.escape(str(result.get("amount", "")))
        symbol = html.escape(str(result.get("symbol", "")))
        amount_line = f"\nReceived: <b>{amount} {symbol}</b>" if amount and symbol else ""
        if str(result.get("purpose") or "credits") == "subscription":
            active_sub = await subscriptions.get_subscription(call.from_user.id)
            plan_name = html.escape(str(active_sub["plan_name"])) if active_sub else "Subscription"
            expiry = active_sub["expires_at"].strftime("%d %b %Y, %H:%M UTC") if active_sub else "Please contact Support"
            paid_role = await role_for(call.from_user.id)
            allowance_label = (
                "Unlimited generation while active"
                if paid_role == "admin"
                else f"{int(active_sub['daily_allowance']):,} daily credits"
                if active_sub
                else "Please contact Support"
            )
            success_text = (
                "<b>Subscription activated!</b>\n"
                f"Plan: <b>{plan_name}</b>\n"
                f"Daily allowance: <b>{allowance_label}</b>\n"
                f"Expires: <b>{expiry}</b>{amount_line}"
            )
        else:
            credits = int(result.get("credits", 0))
            bonus_credits = int(await pool().fetchval(
                """SELECT COALESCE(SUM(cl.amount),0)
                   FROM payments p
                   JOIN credit_ledger cl
                     ON cl.reference='credit-purchase-bonus-50:payment:' || p.tx_hash
                   WHERE p.intent_id=$1""",
                intent_id,
            ) or 0)
            if bonus_credits > 0:
                success_text = (
                    "<b>Payment successful!</b>\n\n"
                    f"<b>Purchased:</b> {credits:,} credits\n"
                    f"<b>50% Bonus:</b> +{bonus_credits:,} G•C\n"
                    f"<b>Total credited:</b> {credits + bonus_credits:,} credits{amount_line}"
                )
            else:
                success_text = (
                    "<b>Payment successful!</b>\n\n"
                    f"<b>{credits:,} credits</b> added to your account.{amount_line}"
                )
        await call.message.edit_text(
            success_text,
            parse_mode=ParseMode.HTML,
            reply_markup=_payment_success_keyboard(),
        )
        if not result.get("already_paid") and result.get("found") and result.get("sweep_tx_hash"):
            if str(result.get("purpose") or "credits") == "subscription":
                try:
                    paid_sub = await subscriptions.get_subscription(call.from_user.id)
                    await _notify_plan_change(
                        call.bot, target_id=call.from_user.id, event="subscribed",
                        plan_name=str(paid_sub["plan_name"] if paid_sub else "Subscription"),
                        expires_at=paid_sub["expires_at"] if paid_sub else None,
                        notify_user=False,
                    )
                except Exception:
                    logger.exception("[SUBSCRIPTION] Purchase alert failed for Telegram ID %s", call.from_user.id)
            commission_info = result.get("referral_commission")
            if commission_info:
                try:
                    await payment_service.notify_unalerted_referral_commissions(call.bot)
                except Exception:
                    logger.warning("[REFERRAL] Crypto Pay commission notification pass failed; background retry remains active", exc_info=True)
            try:
                tx_hash = str(result.get("tx_hash") or "").strip()
                if tx_hash:
                    await payment_service.notify_admin_for_tx_hash(tx_hash, call.bot)
            except Exception:
                logger.exception("[PAYMENT] Purchase notification failed for Telegram ID %s", call.from_user.id)
    elif result.get("pending_confirmations"):
        await call.message.edit_text(
            "<b>Payment detected.</b>\nNetwork confirmations are pending. Please retry shortly.",
            parse_mode=ParseMode.HTML,
            reply_markup=retry_keyboard,
        )
    else:
        await call.message.edit_text(
            "<b>Payment not detected yet.</b>\nWait a minute, then check again.\n\n"
            f"{checkout_details}",
            parse_mode=ParseMode.HTML,
            reply_markup=retry_keyboard,
            disable_web_page_preview=True,
        )


@router.callback_query(F.data == "reply_admin:ai_usage")
@router.callback_query(F.data.startswith("reply_admin:ai_usage:"))
async def admin_ai_usage_report(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return

    try:
        page = max(0, int(call.data.rsplit(":", 1)[1])) if call.data.count(":") > 1 else 0
    except (ValueError, IndexError):
        page = 0

    settings = get_settings()
    balance_text = "DeepSeek API: <b>Not configured</b>"
    if settings.DEEPSEEK_API_KEY:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://api.deepseek.com/user/balance",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Accept": "application/json",
                    },
                )
                response.raise_for_status()
                balance_data = response.json()

            status = "Available" if balance_data.get("is_available") else "Unavailable"
            balances = []
            for info in balance_data.get("balance_infos") or []:
                currency = html.escape(str(info.get("currency") or ""))
                amount = html.escape(str(info.get("total_balance", "N/A")))
                if currency:
                    balances.append(f"{currency} <code>{amount}</code>")
            balance_text = (
                f"DeepSeek API: <b>{status}</b>"
                + (f" · {' · '.join(balances)}" if balances else "")
            )
        except Exception as exc:
            logger.warning(
                "[AI USAGE] DeepSeek balance lookup failed (%s): %s",
                type(exc).__name__,
                exc,
            )
            balance_text = "DeepSeek API: <b>Balance unavailable</b>"

    rows = await repository.get_provider_usage_summary(days=30)
    total_calls = sum(int(row.get("calls") or 0) for row in rows)
    total_input = sum(int(row.get("input_tokens") or 0) for row in rows)
    total_output = sum(int(row.get("output_tokens") or 0) for row in rows)
    total_tokens = sum(int(row.get("total_tokens") or 0) for row in rows)
    cache_hit_tokens = sum(int(row.get("cache_hit_input_tokens") or 0) for row in rows)
    cache_miss_tokens = sum(int(row.get("cache_miss_input_tokens") or 0) for row in rows)
    cache_accounted_tokens = cache_hit_tokens + cache_miss_tokens
    cache_tracked_calls = sum(int(row.get("cache_counter_calls") or 0) for row in rows)
    cache_hit_rate = (
        cache_hit_tokens / cache_accounted_tokens * 100
        if cache_accounted_tokens else 0.0
    )
    priced_rows = [row for row in rows if row.get("estimated_cost_usd") is not None]
    total_cost = sum(float(row["estimated_cost_usd"]) for row in priced_rows)

    latest_rows = rows[:15]
    page_size = 5
    total_pages = max(1, (len(latest_rows) + page_size - 1) // page_size)
    page = min(page, total_pages - 1)
    page_rows = latest_rows[page * page_size:(page + 1) * page_size]

    lines = [
        "<b>AI Usage &amp; Costs</b>",
        "<i>Last 30 days · all provider activity</i>",
        balance_text,
        "",
        f"<b>API calls:</b> <code>{total_calls:,}</code> · <b>Tokens:</b> <code>{total_tokens:,}</code>",
        f"<b>Input:</b> <code>{total_input:,}</code> · <b>Output:</b> <code>{total_output:,}</code>",
        (
            f"<b>Cache:</b> <code>{cache_hit_tokens:,}</code> hits / "
            f"<code>{cache_miss_tokens:,}</code> misses · <code>{cache_hit_rate:.2f}%</code> hit rate"
        ),
        (
            f"<b>Cache counters:</b> <code>{cache_tracked_calls:,}/{total_calls:,}</code> calls"
            if total_calls else "No API calls recorded"
        ),
        f"<b>Estimated cost:</b> <code>${total_cost:.2f}</code>" if priced_rows else "<b>Estimated cost:</b> Not available",
        "",
        f"<b>Latest usage · Page {page + 1}/{total_pages}</b>",
        "<i>15 most recent grouped logs · 5 per page</i>",
        "",
    ]

    if not latest_rows:
        lines.append("No provider usage recorded in the last 30 days.")
    else:
        log_entries = []
        for index, row in enumerate(page_rows, start=(page * page_size) + 1):
            username = str(row.get("username") or "").strip().lstrip("@")
            if username:
                user_label = "@" + username
            else:
                user_label = str(row.get("display_name") or "Username unavailable").strip()

            model = str(row.get("model") or "Unknown model")
            if model.lower().startswith("deepseek/"):
                model = model.split("/", 1)[1]
            mode = str(row.get("mode") or "basic").replace("_", " ").title()
            request_type = str(row.get("request_type") or "request").replace("_", " ").title()
            cost = row.get("estimated_cost_usd")
            cost_text = f"${float(cost):.2f}" if cost is not None else "Cost unavailable"
            cache_calls = int(row.get("cache_counter_calls") or 0)
            if cache_calls:
                cache_text = (
                    f"Cache <code>{int(row.get('cache_hit_input_tokens') or 0):,}</code> hits / "
                    f"<code>{int(row.get('cache_miss_input_tokens') or 0):,}</code> misses "
                    f"(<code>{cache_calls}/{int(row.get('calls') or 0)}</code> calls)"
                )
            else:
                cache_text = "Cache counters not returned"

            latest_at = row.get("latest_at")
            if hasattr(latest_at, "strftime"):
                activity_text = latest_at.strftime("%d %b · %H:%M UTC")
            else:
                activity_text = str(row.get("usage_date") or "")

            log_entries.append(
                f"<b>{index}. {html.escape(user_label)}</b> · "
                f"{html.escape(mode)} · {html.escape(request_type)}\n"
                f"<code>{html.escape(model)}</code> · <code>{int(row.get('calls') or 0):,}</code> calls · "
                f"<code>{int(row.get('total_tokens') or 0):,}</code> tokens\n"
                f"<code>{html.escape(cost_text)}</code> · In <code>{int(row.get('input_tokens') or 0):,}</code> / "
                f"Out <code>{int(row.get('output_tokens') or 0):,}</code>\n"
                f"{cache_text} · <code>{html.escape(activity_text)}</code>"
            )
        lines.append("\n\n\n".join(log_entries))

    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(style="success",  
                text="← Previous",
                callback_data=f"reply_admin:ai_usage:{page - 1}",
            )
        )
    if page < total_pages - 1:
        navigation.append(
            InlineKeyboardButton(style="success",  
                text="Next →",
                callback_data=f"reply_admin:ai_usage:{page + 1}",
            )
        )
    keyboard_rows = [navigation] if navigation else []
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:status")
    ])

    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
    )
    await call.answer()


async def _migrate_paystack_legacy_settings() -> None:
    """Carry forward the previous Volboo pricing rate and business email once."""
    settings = get_settings()
    if settings.PAYSTACK_NGN_PER_USD and settings.PAYSTACK_CUSTOMER_EMAIL:
        return
    try:
        legacy = await volboo_service.get_config()
    except Exception:
        logger.warning("[PAYSTACK CONFIG] Legacy pricing/email migration could not be read.")
        return
    if not legacy:
        return
    if not settings.PAYSTACK_NGN_PER_USD and legacy.get("ngn_per_usd"):
        await secure_config.set_encrypted_setting("PAYSTACK_NGN_PER_USD", str(legacy["ngn_per_usd"]))
    if not settings.PAYSTACK_CUSTOMER_EMAIL and legacy.get("business_email"):
        await secure_config.set_encrypted_setting("PAYSTACK_CUSTOMER_EMAIL", str(legacy["business_email"]))


async def _show_paystack_admin(call: CallbackQuery) -> None:
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    migration_error = ""
    try:
        await _migrate_paystack_legacy_settings()
    except Exception:
        logger.exception("[PAYSTACK CONFIG] Could not migrate legacy settings.")
        migration_error = "Legacy rate/email migration needs attention."
    settings = get_settings()
    enabled = paystack_service.is_enabled()
    configured = bool(str(settings.PAYSTACK_SECRET_KEY or "").strip())
    email_configured = bool(str(settings.PAYSTACK_CUSTOMER_EMAIL or "").strip())
    rate = str(settings.PAYSTACK_NGN_PER_USD or "").strip() or "Not migrated"
    webhook_url = (settings.PUBLIC_BASE_URL.strip().rstrip("/") + "/webhooks/paystack") if settings.PUBLIC_BASE_URL.strip() else "Set PUBLIC_BASE_URL in Railway"
    lines = [
        "<b>Paystack Bank Transfer</b>", "",
        f"<b>Status:</b> {'ENABLED' if enabled else 'DISABLED'}",
        f"<b>Secret Key:</b> {'Saved securely' if configured else 'Not configured'}",
        f"<b>Webhook signing secret:</b> {'Saved securely' if str(settings.PAYSTACK_WEBHOOK_SECRET or '').strip() else 'Uses Secret Key fallback'}",
        f"<b>Business email:</b> {'Migrated securely' if email_configured else 'Not configured'}",
        f"<b>NGN / USD:</b> {html.escape(rate)}",
        "<b>Payment method:</b> Bank Transfer only (Card disabled)",
        "", f"<b>Webhook URL:</b> <code>{html.escape(webhook_url)}</code>",
        "<i>Register this exact HTTPS URL in your Paystack dashboard.</i>",
        "<i>Crypto Pay remains separate and unchanged.</i>",
    ]
    if migration_error:
        lines.extend(["", f"<b>Notice:</b> {html.escape(migration_error)}"])
    rows = [
        [InlineKeyboardButton(style="success",  text="Configure / Update", callback_data="reply_admin:paystack_setup")],
        [InlineKeyboardButton(style="success",  text="Test Connection", callback_data="reply_admin:paystack_test")],
        [InlineKeyboardButton(style="success",  text="Enable", callback_data="reply_admin:paystack_toggle:on"),
         InlineKeyboardButton(style="success",  text="Disable", callback_data="reply_admin:paystack_toggle:off")],
        [InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:status")],
    ]
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), disable_web_page_preview=True)


class _GasCopyMarkupParser(HTMLParser):
    """Wrap visible Gas page text in Telegram code tags without nesting code tags."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.code_depth = 0

    def handle_starttag(self, tag: str, attrs):
        self.parts.append(self.get_starttag_text())
        if tag.lower() == "code":
            self.code_depth += 1

    def handle_endtag(self, tag: str):
        self.parts.append(f"</{tag}>")
        if tag.lower() == "code" and self.code_depth:
            self.code_depth -= 1

    def handle_startendtag(self, tag: str, attrs):
        self.parts.append(self.get_starttag_text())

    def handle_data(self, data: str):
        if data.strip() and self.code_depth == 0:
            self.parts.append(f"<code>{data}</code>")
        else:
            self.parts.append(data)

    def handle_entityref(self, name: str):
        entity = f"&{name};"
        self.parts.append(entity if self.code_depth else f"<code>{entity}</code>")

    def handle_charref(self, name: str):
        entity = f"&#{name};"
        self.parts.append(entity if self.code_depth else f"<code>{entity}</code>")

    def handle_comment(self, data: str):
        self.parts.append(f"<!--{data}-->")


def _gas_copy_markup(text: str) -> str:
    parser = _GasCopyMarkupParser()
    parser.feed(normalize_telegram_newlines(text))
    parser.close()
    return "".join(parser.parts)


def _gas_html_kwargs(kwargs: dict) -> dict:
    kwargs.setdefault("parse_mode", ParseMode.HTML)
    return kwargs


async def _gas_edit_text(message, text: str, **kwargs):
    return await message.edit_text(_gas_copy_markup(text), **_gas_html_kwargs(kwargs))


async def _gas_bot_edit_message_text(bot, text: str, **kwargs):
    return await bot.edit_message_text(_gas_copy_markup(text), **_gas_html_kwargs(kwargs))


async def _gas_answer(message, text: str, **kwargs):
    return await message.answer(_gas_copy_markup(text), **_gas_html_kwargs(kwargs))


async def _show_gas_wallet_admin(call: CallbackQuery) -> None:
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    settings = get_settings()
    key_saved = bool(str(settings.GAS_WALLET_PRIVATE_KEY or "").strip())
    treasury_saved = bool(str(settings.TREASURY_ADDRESS or "").strip())
    sol_key_saved = bool(str(settings.GAS_SOLANA_WALLET_PRIVATE_KEY or "").strip())
    ton_key_saved = bool(str(settings.GAS_TON_WALLET_MNEMONIC or "").strip())
    ton_api_saved = bool(str(settings.TONCENTER_API_KEY or "").strip())
    ton_address = "Not configured"
    if ton_key_saved:
        try:
            ton_address = native_gas_adapter.ton.validate_private_key(settings.GAS_TON_WALLET_MNEMONIC)
        except GasNetworkError:
            ton_address = "Saved phrase needs validation"
    sol_address = "Not configured"
    if sol_key_saved:
        try:
            sol_address = native_gas_adapter.solana.validate_private_key(settings.GAS_SOLANA_WALLET_PRIVATE_KEY)
        except GasNetworkError:
            sol_address = "Saved key needs validation"
    address = "Not configured"
    if key_saved:
        try:
            address = payment_service.validate_gas_wallet_private_key(settings.GAS_WALLET_PRIVATE_KEY)
        except PaymentError:
            address = "Saved key needs validation"
    body = (
        "<b>Gas Wallet Settings</b>\n\n"
        f"<b>EVM Hot Wallet Key:</b> {'Saved encrypted' if key_saved else 'Not configured'}\n"
        f"<b>EVM Wallet Address:</b> <code>{html.escape(address)}</code>\n"
        f"<b>Solana Hot Wallet Key:</b> {'Saved encrypted' if sol_key_saved else 'Not configured'}\n"
        f"<b>Solana Wallet Address:</b> <code>{html.escape(sol_address)}</code>\n"
        f"<b>TON Hot Wallet:</b> {'Saved encrypted' if ton_key_saved else 'Not configured'}\n"
        f"<b>TON Wallet Address:</b> <code>{html.escape(ton_address)}</code>\n"
        f"<b>TON Center API Key:</b> {'Saved encrypted' if ton_api_saved else 'Not configured'}\n"
        f"<b>Treasury Address:</b> {'Configured' if treasury_saved else 'Not configured'}\n"
        f"<b>Native Purchases:</b> {'ENABLED' if settings.GAS_NATIVE_PURCHASES_ENABLED else 'DISABLED'}\n"
        f"<b>Network Mode:</b> {'TESTNET' if settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY else 'MAINNET'}\n"
        f"<b>Mainnet Broadcasts:</b> {'UNLOCKED' if settings.GAS_MAINNET_BROADCAST_ENABLED else 'LOCKED'}\n"
        f"<b>TRON Mainnet Broadcasts:</b> {'UNLOCKED' if settings.GAS_TRON_MAINNET_BROADCAST_ENABLED else 'LOCKED'}\n"
        f"<b>zkSync Era Mainnet:</b> {'ENABLED' if gas_readiness.is_unlocked(gas_readiness.cached_state(), 'zksync', 'mainnet') else 'DISABLED'}\n"
        f"<b>Aptos Mainnet:</b> {'ENABLED' if gas_readiness.is_unlocked(gas_readiness.cached_state(), 'aptos', 'mainnet') else 'DISABLED'}\n"
        f"<b>Aptos Testnet:</b> {'ENABLED' if gas_readiness.is_unlocked(gas_readiness.cached_state(), 'aptos', 'testnet') else 'DISABLED'}\n"
        f"<b>NEAR Mainnet:</b> {'ENABLED' if gas_readiness.is_unlocked(gas_readiness.cached_state(), 'near', 'mainnet') else 'DISABLED'}\n"
        f"<b>NEAR Testnet:</b> {'ENABLED' if gas_readiness.is_unlocked(gas_readiness.cached_state(), 'near', 'testnet') else 'DISABLED'}\n"
        "Native purchases are disabled by default and use testnet until a Super Admin explicitly switches the network. "
        "The EVM hot-wallet private key is encrypted in Noyra's runtime configuration and is never displayed."
    )
    purchase_label = "Disable Native Purchases" if settings.GAS_NATIVE_PURCHASES_ENABLED else "Enable Native Purchases"
    network_label = "Switch to Mainnet" if settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY else "Switch to Testnet"
    network_callback = "reply_admin:gas_mainnet_confirm" if settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY else "reply_admin:gas_network_mode:testnet"
    try:
        multichain_wallets = json.loads(str(settings.GAS_MULTICHAIN_WALLETS_JSON or "{}"))
    except (TypeError, ValueError):
        multichain_wallets = {}
    if not isinstance(multichain_wallets, dict):
        multichain_wallets = {}
    try:
        non_evm_wallets = json.loads(str(settings.GAS_NON_EVM_WALLETS_JSON or "{}"))
    except (TypeError, ValueError):
        non_evm_wallets = {}
    if not isinstance(non_evm_wallets, dict):
        non_evm_wallets = {}
    multichain_rows = []
    for network_key, network_display_name in (
        ("opbnb", "opBNB"), ("cronos", "Cronos"), ("berachain", "Berachain"),
        ("monad", "Monad"), ("hyperevm", "HyperEVM"), ("sei", "Sei EVM"),
        ("zksync", "zkSync Era"),
    ):
        multichain_rows.append([
            InlineKeyboardButton(style="success", 
                text=f"{network_display_name} Mainnet {'✓' if multichain_wallets.get(network_key + ':mainnet') else '＋'}",
                callback_data=f"reply_admin:gas_multichain_key:{network_key}:mainnet",
            ),
            InlineKeyboardButton(style="success", 
                text=f"{network_display_name} Testnet {'✓' if multichain_wallets.get(network_key + ':testnet') else '＋'}",
                callback_data=f"reply_admin:gas_multichain_key:{network_key}:testnet",
            ),
        ])
    def non_evm_wallet_is_ready(network_key: str, environment: str) -> bool:
        entry = non_evm_wallets.get(f"{network_key}:{environment}")
        if network_key == "near":
            return isinstance(entry, dict) and bool(entry.get("account_id")) and bool(entry.get("private_key"))
        return bool(entry)

    non_evm_rows = []
    for network_key, network_display_name in (
        ("tron", "TRON"), ("sui", "SUI"), ("aptos", "Aptos"),
        ("near", "NEAR"),
    ):
        non_evm_rows.append([
            InlineKeyboardButton(style="success",  text=f"{network_display_name} Mainnet {chr(10003) if non_evm_wallet_is_ready(network_key, 'mainnet') else chr(65291)}", callback_data=f"reply_admin:gas_non_evm_key:{network_key}:mainnet"),
            InlineKeyboardButton(style="success",  text=f"{network_display_name} Testnet {chr(10003) if non_evm_wallet_is_ready(network_key, 'testnet') else chr(65291)}", callback_data=f"reply_admin:gas_non_evm_key:{network_key}:testnet"),
        ])
    non_evm_probe_rows = [
        [InlineKeyboardButton(style="success",  text="Check TRON Mainnet (Read-only)", callback_data="reply_admin:gas_non_evm_probe:tron:mainnet")],
        *[
            [InlineKeyboardButton(style="success",  text=f"Check {label} Testnet RPC", callback_data=f"reply_admin:gas_non_evm_probe:{network}")]
            for network, label in (("tron", "TRON"), ("sui", "SUI"), ("aptos", "Aptos"), ("near", "NEAR"))
        ],
    ]
    await _gas_edit_text(call.message,
        body, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Set / Update EVM Hot Wallet Key", callback_data="reply_admin:gas_wallet_key")],
            [InlineKeyboardButton(style="success",  text="Set / Update Solana Hot Wallet Key", callback_data="reply_admin:gas_solana_wallet_key")],
            [InlineKeyboardButton(style="success",  text="Set / Update TON Hot Wallet Phrase", callback_data="reply_admin:gas_ton_wallet_key")],
            [InlineKeyboardButton(style="success",  text="Set / Update TON Center API Key", callback_data="reply_admin:gas_ton_api_key")],
            *multichain_rows,
            *non_evm_rows,
            *non_evm_probe_rows,
            [InlineKeyboardButton(style="success",  text=("Lock TRON Mainnet Broadcasts" if settings.GAS_TRON_MAINNET_BROADCAST_ENABLED else "Enable TRON Mainnet Broadcasts"), callback_data="reply_admin:gas_tron_mainnet_toggle")],
            [InlineKeyboardButton(style="success",  text=("Lock All Mainnet Broadcasts" if settings.GAS_MAINNET_BROADCAST_ENABLED else "Enable All Mainnet Broadcasts"), callback_data="reply_admin:gas_mainnet_broadcast_toggle")],
            [InlineKeyboardButton(style="success",  text=("Disable zkSync Mainnet" if gas_readiness.is_unlocked(gas_readiness.cached_state(), "zksync", "mainnet") else "Enable zkSync Mainnet"), callback_data="reply_admin:gas_zksync_mainnet_toggle")],
            [InlineKeyboardButton(style="success",  text=("Disable Aptos Mainnet" if gas_readiness.is_unlocked(gas_readiness.cached_state(), "aptos", "mainnet") else "Enable Aptos Mainnet"), callback_data="reply_admin:gas_aptos_mainnet_toggle")],
            [InlineKeyboardButton(style="success",  text=("Disable Aptos Testnet" if gas_readiness.is_unlocked(gas_readiness.cached_state(), "aptos", "testnet") else "Enable Aptos Testnet"), callback_data="reply_admin:gas_aptos_testnet_toggle")],
            [InlineKeyboardButton(style="success",  text=("Disable NEAR Mainnet" if gas_readiness.is_unlocked(gas_readiness.cached_state(), "near", "mainnet") else "Enable NEAR Mainnet"), callback_data="reply_admin:gas_near_mainnet_toggle")],
            [InlineKeyboardButton(style="success",  text=("Disable NEAR Testnet" if gas_readiness.is_unlocked(gas_readiness.cached_state(), "near", "testnet") else "Enable NEAR Testnet"), callback_data="reply_admin:gas_near_testnet_toggle")],
            [InlineKeyboardButton(style="success",  text="Check All EVM Networks (Read-only)", callback_data="reply_admin:gas_evm_diagnostics")],
            [InlineKeyboardButton(style="success",  text="Coming Soon Network Readiness", callback_data="gasr:list")],
            [InlineKeyboardButton(style="success",  text=purchase_label, callback_data="reply_admin:gas_purchases_toggle")],
            [InlineKeyboardButton(style="success",  text=network_label, callback_data=network_callback)],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:status")],
        ]),
    )


@router.callback_query(F.data == "reply_admin:gas_wallets")
async def admin_gas_wallets(call: CallbackQuery):
    await _show_gas_wallet_admin(call)
    await call.answer()



@router.callback_query(F.data == "reply_admin:gas_evm_diagnostics")
async def admin_gas_evm_diagnostics(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Run wallet diagnostics only in your private Noyra chat.", show_alert=True)
        return
    await call.answer("Checking EVM RPCs and wallet balances…")
    try:
        reports = await run_evm_readonly_diagnostics()
    except Exception:
        logger.warning("[GAS EVM DIAGNOSTICS] Read-only check failed.", exc_info=True)
        await _gas_edit_text(
            call.message,
            "<b>EVM diagnostics could not complete.</b>\n\nNo settings or wallet data were changed.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return

    intro = [
        "<b>EVM Gas Network Diagnostics</b>",
        "Read-only RPC, chain ID, public wallet address and native balance checks.",
        "No signing, broadcast, quote creation or settings changes.",
        "",
    ]
    records = []
    for item in reports:
        status = "✓ RPC" if item.get("rpc_ok") else "✗ RPC"
        chain = item.get("observed_chain_id", item["chain_id"])
        record = [
            f"<b>{html.escape(item['network'])} · {item['environment'].upper()}</b> — {status} · chain {chain}"
        ]
        if item.get("wallet_address"):
            record.append(f"Wallet: <code>{html.escape(item['wallet_address'])}</code>")
        else:
            record.append("Wallet: not configured / unavailable")
        if item.get("balance") is not None:
            record.append(f"Balance: <code>{html.escape(item['balance'])} {html.escape(item['asset'])}</code>")
        if item.get("error"):
            record.append(f"Note: {html.escape(str(item['error'])[:120])}")
        records.append("\n".join(record))

    # Telegram messages are limited to 4096 characters; split only between networks.
    chunks = []
    current = "\n".join(intro)
    for record in records:
        candidate = current + "\n\n" + record
        if len(candidate) > 3400 and current != "\n".join(intro):
            chunks.append(current)
            current = record
        else:
            current = candidate
    if current:
        chunks.append(current)

    await _gas_edit_text(
        call.message,
        chunks[0],
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
    )
    for chunk in chunks[1:]:
        await call.message.answer(chunk, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "reply_admin:gas_zksync_mainnet_toggle")
async def admin_gas_zksync_mainnet_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        state = await gas_readiness.load_state()
        currently_enabled = gas_readiness.is_unlocked(state, "zksync", "mainnet")
        await gas_readiness.set_manual_enabled("zksync", "mainnet", call.from_user.id, not currently_enabled)
        await _show_gas_wallet_admin(call)
        await call.answer(
            "zkSync Era Mainnet enabled." if not currently_enabled else "zkSync Era Mainnet disabled.",
            show_alert=True,
        )
    except Exception:
        logger.exception("[GAS ZKSYNC] Manual Mainnet toggle failed.")
        await call.answer("Could not change zkSync Mainnet state.", show_alert=True)


@router.callback_query(F.data.in_({"reply_admin:gas_aptos_mainnet_toggle", "reply_admin:gas_aptos_testnet_toggle"}))
async def admin_gas_aptos_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    environment = "mainnet" if call.data.endswith("_mainnet_toggle") else "testnet"
    try:
        state = await gas_readiness.load_state()
        currently_enabled = gas_readiness.is_unlocked(state, "aptos", environment)
        await gas_readiness.set_manual_enabled("aptos", environment, call.from_user.id, not currently_enabled)
        await _show_gas_wallet_admin(call)
        await call.answer(
            f"Aptos {environment.title()} enabled." if not currently_enabled else f"Aptos {environment.title()} disabled.",
            show_alert=True,
        )
    except Exception:
        logger.exception("[GAS APTOS] Manual %s toggle failed.", environment)
        await call.answer("Could not change Aptos network state.", show_alert=True)


@router.callback_query(F.data.in_({"reply_admin:gas_near_mainnet_toggle", "reply_admin:gas_near_testnet_toggle"}))
async def admin_gas_near_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    environment = "mainnet" if call.data.endswith("_mainnet_toggle") else "testnet"
    try:
        state = await gas_readiness.load_state()
        currently_enabled = gas_readiness.is_unlocked(state, "near", environment)
        await gas_readiness.set_manual_enabled("near", environment, call.from_user.id, not currently_enabled)
        await _show_gas_wallet_admin(call)
        await call.answer(
            f"NEAR {environment.title()} enabled." if not currently_enabled else f"NEAR {environment.title()} disabled.",
            show_alert=True,
        )
    except Exception:
        logger.exception("[GAS NEAR] Manual %s toggle failed.", environment)
        await call.answer("Could not change NEAR network state.", show_alert=True)


@router.callback_query(F.data == "reply_admin:gas_purchases_toggle")
async def admin_gas_purchases_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    current = bool(get_settings().GAS_NATIVE_PURCHASES_ENABLED)
    await secure_config.set_encrypted_setting("GAS_NATIVE_PURCHASES_ENABLED", not current)
    await _show_gas_wallet_admin(call)
    await call.answer("Native Gas purchases enabled." if not current else "Native Gas purchases disabled.")


@router.callback_query(F.data == "reply_admin:gas_mainnet_confirm")
async def admin_gas_mainnet_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await _gas_edit_text(call.message,
        "<b>Switch Gas Purchases to Mainnet?</b>\n\n"
        "This selects Mainnet RPCs for diagnostics. Mainnet broadcasts remain hard-locked in code, even if Native Purchases is toggled on. No real transfer can be sent during this testing phase.\n\n"
        "Keep the broadcast lock in place until every network has passed its Mainnet checks and you explicitly approve live purchases.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Confirm Mainnet Testing Mode", callback_data="reply_admin:gas_network_mode:mainnet")],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data="reply_admin:gas_wallets")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:gas_network_mode:"))
async def admin_gas_network_mode(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    mode = call.data.rsplit(":", 1)[-1]
    if mode not in {"mainnet", "testnet"}:
        await call.answer("Invalid Gas network mode.", show_alert=True)
        return
    await secure_config.set_encrypted_setting("GAS_NATIVE_PURCHASES_TESTNET_ONLY", mode == "testnet")
    await _show_gas_wallet_admin(call)
    await call.answer("Gas network set to " + mode.upper())


@router.callback_query(F.data.startswith("reply_admin:gas_multichain_key:"))
async def admin_gas_multichain_wallet_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering a wallet key.", show_alert=True)
        return
    parts = call.data.split(":")
    if len(parts) != 4 or parts[2] not in {"opbnb", "cronos", "berachain", "monad", "hyperevm", "sei", "zksync"} or parts[3] not in {"mainnet", "testnet"}:
        await call.answer("Invalid network wallet selection.", show_alert=True)
        return
    key_id = f"{parts[2]}:{parts[3]}"
    _pending_admin_actions[int(call.from_user.id)] = f"gas_multichain_wallet:{key_id}"
    await call.message.answer(
        f"<b>Set {html.escape(parts[2].upper())} {parts[3].upper()} Gas Wallet</b>\n\n"
        "Send the EVM private key in this private chat. Noyra validates its public address, "
        "encrypts it in Neon runtime config, and deletes your input message. "
        "The Mainnet and Testnet keys are stored separately. Never send a key in a group. "
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_mainnet_broadcast_toggle")
async def admin_gas_mainnet_broadcast_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if not call.message or call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Use this control in your private Noyra chat.", show_alert=True)
        return
    currently_enabled = bool(get_settings().GAS_MAINNET_BROADCAST_ENABLED)
    action = "LOCK" if currently_enabled else "UNLOCK"
    warning = (
        "This will permit real Mainnet transactions wherever the other purchase, wallet, "
        "and network-readiness checks also allow them. It does not enable those separate controls."
        if not currently_enabled else
        "This will block the global Mainnet broadcast path again."
    )
    await _gas_edit_text(
        call.message,
        f"<b>{action} Global Mainnet Broadcasts?</b>\n\n"
        f"{warning}\n\n"
        "Only proceed if Mainnet wallet funding, network checks, and transaction handling have been verified.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success", text=f"Confirm {action} Mainnet Broadcasts", callback_data="reply_admin:gas_mainnet_broadcast_confirm")],
            [InlineKeyboardButton(style="success", text="Cancel", callback_data="reply_admin:gas_wallets")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_mainnet_broadcast_confirm")
async def admin_gas_mainnet_broadcast_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if not call.message or call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Use this control in your private Noyra chat.", show_alert=True)
        return
    current = bool(get_settings().GAS_MAINNET_BROADCAST_ENABLED)
    try:
        await secure_config.set_encrypted_setting("GAS_MAINNET_BROADCAST_ENABLED", not current)
        await _show_gas_wallet_admin(call)
        await call.answer(
            "Global Mainnet broadcasts unlocked." if not current else "Global Mainnet broadcasts locked.",
            show_alert=True,
        )
    except Exception:
        logger.exception("[GAS MAINNET] Global broadcast switch update failed.")
        await call.answer("Could not update the encrypted Mainnet broadcast setting.", show_alert=True)


@router.callback_query(F.data == "reply_admin:gas_tron_mainnet_toggle")
async def admin_gas_tron_mainnet_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    current = bool(get_settings().GAS_TRON_MAINNET_BROADCAST_ENABLED)
    if not current:
        if bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY):
            await call.answer("Switch Gas to Mainnet mode first.", show_alert=True)
            return
        try:
            wallets = json.loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
        except (TypeError, ValueError):
            wallets = {}
        private_key = str(wallets.get("tron:mainnet") or "") if isinstance(wallets, dict) else ""
        if not private_key:
            await call.answer("Configure the encrypted TRON Mainnet wallet first.", show_alert=True)
            return
        try:
            from .gas_non_evm import inspect_tron_mainnet_wallet
            wallet = await inspect_tron_mainnet_wallet(private_key)
        except Exception:
            await call.answer("TRON wallet verification failed. Broadcasts remain locked.", show_alert=True)
            return
        if not wallet.get("account_activated") or int(wallet.get("balance_sun") or 0) <= 0:
            await call.answer("Activate and fund the TRON treasury wallet before enabling broadcasts.", show_alert=True)
            return
    await secure_config.set_encrypted_setting("GAS_TRON_MAINNET_BROADCAST_ENABLED", not current)
    await _show_gas_wallet_admin(call)
    await call.answer("TRON Mainnet broadcasts unlocked." if not current else "TRON Mainnet broadcasts locked.")


# ---- Coming Soon native Gas network readiness (Super Admin only) -------------
# Eight networks x two environments, locked by default. Callback data: gasr:<action>:<network>:<env>.

def _gasr_parse(data: str) -> tuple[str, str, str] | None:
    parts = str(data or "").split(":")
    if len(parts) != 4 or parts[1] not in {"d", "uc", "u", "rc", "r", "cfg", "val"}:
        return None
    try:
        spec = gas_readiness.spec_for(parts[2])
        env = gas_readiness.check_environment(parts[3])
    except gas_readiness.ReadinessError:
        return None
    return parts[1], spec.key, env


async def _gasr_require_super_admin(call: CallbackQuery) -> bool:
    if await role_for(call.from_user.id) != "super_admin" or not gas_readiness.is_super_admin(call.from_user.id):
        await call.answer("Super Admin access is required.", show_alert=True)
        return False
    return True


@router.callback_query(F.data == "gasr:list")
async def admin_gasr_list(call: CallbackQuery):
    if not await _gasr_require_super_admin(call):
        return
    state = gas_readiness.cached_state()
    rows = []
    for key, spec in gas_readiness.NETWORKS.items():
        if key in {"zksync", "aptos", "near"}:
            continue  # zkSync, Aptos and NEAR have direct ON/OFF controls in Gas Wallet Settings.
        rows.append([
            InlineKeyboardButton(style="success", 
                text=f"{spec.name} {env.title()}: {'UNLOCKED' if gas_readiness.is_unlocked(state, key, env) else 'LOCKED'}"[:64],
                callback_data=f"gasr:d:{key}:{env}",
            )
            for env in gas_readiness.ENVIRONMENTS
        ])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:gas_wallets")])
    await _gas_edit_text(
        call.message,
        "<b>Coming Soon Network Readiness</b>\n\n"
        "Every network and environment is locked by default and unlocks independently. "
        "Unlocking never enables the public catalogue entry and never sends a transaction.",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("gasr:d:"))
async def admin_gasr_detail(call: CallbackQuery):
    if not await _gasr_require_super_admin(call):
        return
    parsed = _gasr_parse(call.data)
    if not parsed:
        await call.answer("Invalid network selection.", show_alert=True)
        return
    _, key, env = parsed
    await call.answer("Running read-only checks…")
    try:
        state = await gas_readiness.load_state()
        report = await gas_readiness.evaluate(key, env, state=state)
    except Exception:
        logger.warning("[GAS READINESS] Detail check failed.", exc_info=True)
        await call.answer("Readiness check failed; the network stays locked.", show_alert=True)
        return
    spec = gas_readiness.NETWORKS[key]
    esc = html.escape
    body = (
        f"<b>{esc(spec.name)} · {env.upper()}</b>\n\n"
        f"<b>Lock:</b> {'LOCKED' if report.locked else 'UNLOCKED'}\n"
        f"<b>Ready:</b> {'yes' if report.ready else 'no'}\n"
        f"<b>Wallet:</b> <code>{esc(report.address or 'not available')}</code>\n"
        f"<b>Native balance:</b> {esc(str(report.balance)) if report.balance is not None else 'unknown'} {esc(spec.asset)}\n"
        f"<b>Required reserve:</b> {esc(str(report.required_reserve)) if report.required_reserve is not None else 'not set'} {esc(spec.asset)}\n"
        f"<b>Validation:</b> {esc(report.validation_status)}\n"
        f"<b>Blocker:</b> {esc(report.blocker or 'none')}"
    )
    keyboard = [
        [InlineKeyboardButton(style="success",  text="Unlock", callback_data=f"gasr:uc:{key}:{env}"),
         InlineKeyboardButton(style="success",  text="Relock", callback_data=f"gasr:rc:{key}:{env}")],
        [InlineKeyboardButton(style="success",  text="Set reserve / address", callback_data=f"gasr:cfg:{key}:{env}")],
    ]
    if env == "testnet":
        keyboard.append([InlineKeyboardButton(style="success",  text="Record testnet validation tx", callback_data=f"gasr:val:{key}:{env}")])
    keyboard.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="gasr:list")])
    await _gas_edit_text(call.message, body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))


@router.callback_query(F.data.startswith("gasr:uc:"))
@router.callback_query(F.data.startswith("gasr:rc:"))
async def admin_gasr_confirm(call: CallbackQuery):
    if not await _gasr_require_super_admin(call):
        return
    parsed = _gasr_parse(call.data)
    if not parsed:
        await call.answer("Invalid network selection.", show_alert=True)
        return
    action, key, env = parsed
    spec = gas_readiness.NETWORKS[key]
    unlocking = action == "uc"
    await _gas_edit_text(
        call.message,
        f"<b>{'Unlock' if unlocking else 'Relock'} {html.escape(spec.name)} {env.upper()}?</b>\n\n"
        + ("Fresh read-only checks run first and any failure keeps it locked. No transaction is sent. "
           "Funding alone never unlocks." if unlocking else
           "New quotes and purchases stop at once. Orders already in flight keep reconciling by their saved hash."),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text=f"Confirm {'Unlock' if unlocking else 'Relock'}", callback_data=f"gasr:{'u' if unlocking else 'r'}:{key}:{env}")],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"gasr:d:{key}:{env}")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("gasr:u:"))
@router.callback_query(F.data.startswith("gasr:r:"))
async def admin_gasr_apply(call: CallbackQuery):
    if not await _gasr_require_super_admin(call):
        return
    parsed = _gasr_parse(call.data)
    if not parsed:
        await call.answer("Invalid network selection.", show_alert=True)
        return
    action, key, env = parsed
    try:
        if action == "u":
            await gas_readiness.unlock(key, env, call.from_user.id, confirm=gas_readiness.unlock_phrase(key, env))
            await call.answer(f"{gas_readiness.NETWORKS[key].name} {env} unlocked.", show_alert=True)
        else:
            await gas_readiness.relock(key, env, call.from_user.id, confirm=gas_readiness.relock_phrase(key, env))
            await call.answer(f"{gas_readiness.NETWORKS[key].name} {env} relocked.", show_alert=True)
    except gas_readiness.ReadinessError as exc:
        await call.answer(str(exc)[:190], show_alert=True)
    except Exception:
        logger.warning("[GAS READINESS] Unexpected failure; the network stays as it was.", exc_info=True)
        await call.answer("The change failed. Lock state is unchanged.", show_alert=True)


@router.callback_query(F.data.startswith("gasr:cfg:"))
@router.callback_query(F.data.startswith("gasr:val:"))
async def admin_gasr_input(call: CallbackQuery):
    if not await _gasr_require_super_admin(call):
        return
    parsed = _gasr_parse(call.data)
    if not parsed:
        await call.answer("Invalid network selection.", show_alert=True)
        return
    action, key, env = parsed
    _pending_admin_actions[int(call.from_user.id)] = f"gasr_{action}:{key}:{env}"
    prompt = (
        "Send: <code>MIN_RESERVE REPRESENTATIVE_TRANSFER EXPECTED_ADDRESS</code> (native units). "
        "Saving resets this pair to LOCKED. Send /cancel to stop."
        if action == "cfg" else
        "Send the transaction hash of a completed Noyra testnet purchase. It is re-verified on-chain. Send /cancel to stop."
    )
    await call.message.answer(prompt, parse_mode=ParseMode.HTML)
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:gas_non_evm_probe:"))
async def admin_gas_non_evm_probe(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    parts = call.data.split(":")
    network = parts[2].lower() if len(parts) > 2 else ""
    environment = parts[3].lower() if len(parts) == 4 else "testnet"
    if network not in {"tron", "sui", "aptos", "near"} or environment not in {"mainnet", "testnet"}:
        await call.answer("Invalid network.", show_alert=True)
        return
    if environment == "mainnet" and network != "tron":
        await call.answer("Only TRON Mainnet diagnostics are available here.", show_alert=True)
        return
    if environment == "mainnet":
        try:
            wallet_map = json.loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
        except (TypeError, ValueError):
            wallet_map = {}
        private_key = str(wallet_map.get("tron:mainnet") or "") if isinstance(wallet_map, dict) else ""
        if not private_key:
            await call.answer("Set the TRON Mainnet wallet key first.", show_alert=True)
            return
        await call.answer("Checking TRON Mainnet wallet…")
        try:
            from .gas_non_evm import inspect_tron_mainnet_wallet
            result = await inspect_tron_mainnet_wallet(private_key)
            address = html.escape(str(result["wallet_address"]))
            balance = html.escape(str(result["balance_trx"]))
            height = html.escape(str(result["latest_block_height"]))
            free_bandwidth = html.escape(str(result["free_bandwidth_available"]))
            staked_bandwidth = html.escape(str(result["staked_bandwidth_available"]))
            fee = result.get("transaction_fee_sun_per_bandwidth")
            fee_text = html.escape(str(fee)) if fee is not None else "Unavailable"
            account_state = "Activated" if result["account_activated"] else "Not activated"
            await _gas_edit_text(
                call.message,
                "<b>TRON Mainnet diagnostics passed.</b>\n\n"
                f"<b>Wallet:</b> <code>{address}</code>\n"
                f"<b>Account:</b> {account_state}\n"
                f"<b>Balance:</b> <code>{balance} TRX</code>\n"
                f"<b>Latest block:</b> <code>{height}</code>\n"
                f"<b>Free bandwidth:</b> <code>{free_bandwidth}</code>\n"
                f"<b>Staked bandwidth:</b> <code>{staked_bandwidth}</code>\n"
                f"<b>Bandwidth fee:</b> <code>{fee_text} SUN/byte</code>\n\n"
                "<b>Read-only test only.</b> No signing, broadcast, or user purchases.",
                parse_mode=ParseMode.HTML,
                reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
            )
        except Exception as exc:
            logger.warning("[GAS NETWORK] TRON mainnet wallet diagnostic failed (%s).", type(exc).__name__)
            await _gas_edit_text(
                call.message,
                "<b>TRON Mainnet diagnostic failed.</b>\n\nCheck the saved Mainnet wallet key or try again later. No transaction was signed or broadcast.",
                parse_mode=ParseMode.HTML,
                reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
            )
        return
    await call.answer("Checking testnet RPC...")
    try:
        result = await probe_non_evm_network(network, "testnet")
        height = html.escape(str(result.get("height") or "available"))
        label = html.escape(str(result.get("network") or network.upper()))
        await _gas_edit_text(
            call.message,
            f"<b>{label} RPC reachable.</b>\n\nLatest network height: <code>{height}</code>\nRead-only check completed. No wallet key or funds were used.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
    except Exception as exc:
        logger.warning("[GAS NETWORK] %s testnet RPC probe failed (%s).", network.upper(), type(exc).__name__)
        await _gas_edit_text(
            call.message,
            f"<b>{network.upper()} Testnet RPC unavailable.</b>\n\nTry again later or configure a dedicated RPC provider.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )


@router.callback_query(F.data.startswith("reply_admin:gas_non_evm_key:"))
async def admin_gas_non_evm_wallet_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering a wallet key.", show_alert=True)
        return
    parts = call.data.split(":")
    if len(parts) != 4 or parts[2] not in {"tron", "sui", "aptos", "near"} or parts[3] not in {"mainnet", "testnet"}:
        await call.answer("Invalid non-EVM wallet selection.", show_alert=True)
        return
    network, environment = parts[2], parts[3]
    _pending_admin_actions[int(call.from_user.id)] = f"gas_non_evm_wallet:{network}:{environment}"
    await call.message.answer(
        f"<b>Set {network.upper()} {environment.upper()} Gas Wallet</b>\n\n"
        ("For NEAR, send your signer account ID followed by one space and the exported Ed25519 private key "
         "(example: <code>account.near ed25519:...</code>), or a 64-character hex seed. "
         "NEAR requires both the account ID and its access key. For TRON, SUI and Aptos, send a 64-character hex private seed. "
         "Do not send a recovery phrase. Noyra validates the key, encrypts it in Neon, and deletes your input. "
         "Use separate Mainnet and Testnet keys. Mainnet purchases remain locked until explicitly approved. Send /cancel to stop."),
        parse_mode=ParseMode.HTML,
    )
    await call.answer()

@router.callback_query(F.data == "reply_admin:gas_wallet_key")
async def admin_gas_wallet_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering a wallet key.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "gas_evm_wallet_key"
    await call.message.answer(
        "<b>Set EVM Gas Hot Wallet Key</b>\n\n"
        "Send the EVM private key in this private chat. Noyra will validate the derived public address, "
        "encrypt the key in Neon runtime config, and delete your input message.\n\n"
        "The same EVM hot wallet can operate on Ethereum and BNB Smart Chain. "
        "Never send this key in a group. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_ton_wallet_key")
async def admin_gas_ton_wallet_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering a TON recovery phrase.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "gas_ton_wallet_mnemonic"
    await call.message.answer(
        "<b>Set TON Gas Hot Wallet</b>\n\n"
        "Send the 24-word TON Wallet V5R1 recovery phrase in this private chat. "
        "Noyra will validate the derived wallet address, encrypt the phrase in Neon runtime config, "
        "and delete your input message.\n\n"
        "Never send this phrase in a group or share it with anyone. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_ton_api_key")
async def admin_gas_ton_api_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering the TON Center API key.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "gas_toncenter_api_key"
    await call.message.answer(
        "<b>Set TON Center API Key</b>\n\n"
        "Send the TON Center API key in this private chat. Noyra will encrypt it in Neon runtime config "
        "and delete your input message. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_solana_wallet_key")
async def admin_gas_solana_wallet_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Open Noyra in a private chat before entering a Solana wallet key.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "gas_solana_wallet_key"
    await call.message.answer(
        "<b>Set Solana Gas Hot Wallet Key</b>\n\n"
        "Send a Solana base58 secret key or 64-byte JSON secret-key array in this private chat. "
        "Noyra will validate the public address, encrypt the key in Neon runtime config, and delete your input message.\n\n"
        "This key is separate from the EVM wallet. Never send it in a group. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()

@router.callback_query(F.data == "reply_admin:paystack")
async def admin_paystack_home(call: CallbackQuery):
    await _show_paystack_admin(call)
    await call.answer()


@router.callback_query(F.data == "reply_admin:paystack_setup")
async def admin_paystack_setup(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Open Noyra in a private chat before entering Paystack credentials.", show_alert=True)
        return
    try:
        await _migrate_paystack_legacy_settings()
    except Exception:
        logger.exception("[PAYSTACK CONFIG] Legacy settings migration failed.")
    _pending_admin_actions[call.from_user.id] = "paystack_setup"
    await call.message.answer(
        "<b>Configure Paystack</b>\n\n"
        "Send the following in ONE private message, separated by |:\n"
        "<code>PAYSTACK_SECRET_KEY | WEBHOOK_SIGNING_SECRET</code>\n\n"
        "Use <code>-</code> for the webhook signing secret if Paystack only provides your API Secret Key; Noyra will use the API key for legacy webhook signatures. "
        "Your existing Volboo NGN/USD rate and business email are carried over automatically. "
        "The credentials are encrypted in Noyra's database, and this message is deleted after submission.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML)
    await call.answer()


@router.callback_query(F.data == "reply_admin:paystack_test")
async def admin_paystack_test(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.answer("Testing Paystack…")
    try:
        await call.message.answer(await paystack_service.test_connection())
    except PaystackError as exc:
        await call.message.answer(f"Paystack test failed: {html.escape(str(exc))}")


@router.callback_query(F.data.startswith("reply_admin:paystack_toggle:"))
async def admin_paystack_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    enabled = call.data.endswith(":on")
    try:
        if enabled:
            await _migrate_paystack_legacy_settings()
            await paystack_service.test_connection()
            if not get_settings().PAYSTACK_CUSTOMER_EMAIL or not get_settings().PAYSTACK_NGN_PER_USD:
                raise PaystackError("The previous Naira business email or NGN/USD rate could not be migrated.")
        await secure_config.set_encrypted_setting("PAYSTACK_ENABLED", enabled)
    except (PaystackError, ValueError, RuntimeError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    await _show_paystack_admin(call)
    await call.answer()




@router.callback_query(F.data == "reply_admin:payments")
async def admin_payments_home(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    methods = await payment_service.list_methods(enabled_only=False)
    payments = await payment_service.list_payments(limit=12)
    lines = ["<b>Payment Operations</b>", "", "<b>Payment methods</b>"]
    if not methods:
        lines.append("No methods configured.")
    for method in methods:
        state = "ENABLED" if method["enabled"] else "DISABLED"
        lines.append(
            f"#{int(method['id'])} {state} · {html.escape(str(method['token_symbol']))} · "
            f"{html.escape(str(method['network_name']))} · chain {int(method['chain_id'])}"
        )
    lines.extend(["", "<b>Recent payments</b>"])
    if not payments:
        lines.append("No payments recorded yet.")
    retry_rows = []
    for payment in payments:
        lines.append(
            f"#{payment['id']} · {html.escape(str(payment['status']))} · "
            f"{int(payment['credits']):,} credits · TG {payment['telegram_id']}"
        )
        if payment["status"] == "sweep_failed":
            retry_rows.append([InlineKeyboardButton(style="success",  
                text=f"Retry sweep #{payment['id']}",
                callback_data=f"reply_admin:sweep_retry:{payment['id']}",
            )])
    rows = retry_rows + [
        [InlineKeyboardButton(style="success",  text="Add Method", callback_data="reply_admin:payment_method_add")],
        [
            InlineKeyboardButton(style="success",  text="Enable", callback_data="reply_admin:payment_method_action:1"),
            InlineKeyboardButton(style="success",  text="Disable", callback_data="reply_admin:payment_method_action:0"),
        ],
        [InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:status")],
    ]
    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:payment_method_action:"))
async def admin_payment_method_action_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    enabled = call.data.rsplit(":", 1)[-1] == "1"
    user_id = int(call.from_user.id)
    # Starting a payment-method selection must take ownership of this prompt.
    # Clear a leftover admin user lookup so its message handler cannot consume
    # the numeric method ID (for example, "3") instead of this workflow.
    _pending_admin_actions.pop(user_id, None)
    await _clear_admin_user_search_session(user_id)
    _pending_payment_method_action[user_id] = enabled
    await call.message.answer(
        "Send the payment method number to " + ("enable" if enabled else "disable") +
        ". For example, send 3. Send /cancel to stop."
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:payment_method_remove:"))
async def admin_payment_method_remove(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    method_id = int(call.data.rsplit(":", 1)[-1])
    try:
        removed = await payment_service.remove_method(method_id)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await call.answer("Method removed." if removed else "Method not found.", show_alert=True)
    await admin_payments_home(call)


@router.callback_query(F.data == "reply_admin:payment_method_add")
async def admin_payment_method_add_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_payment_method_add[call.from_user.id] = {"step": "single"}
    await call.message.answer(
        "<b>Add Payment Method · One Step</b>\n\n"
        "Send all 7 values in one message, separated by | in this order:\n"
        "<code>TOKEN | NETWORK | CHAIN_ID | CONTRACT_ADDRESS | DECIMALS | RPC_URL | EXPLORER_URL</code>\n\n"
        "Example format (replace with the real contract and endpoints):\n"
        "<code>USDC | Base | 8453 | 0x... | 6 | https://rpc.example | https://explorer.example</code>\n\n"
        "The method code and display name are generated automatically.\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


async def _handle_payment_method_add_input(message: Message) -> bool:
    user_id = message.from_user.id
    action = _pending_payment_method_action.get(user_id)
    if action is not None:
        value = (message.text or "").strip()
        if value.lower() == "/cancel":
            _pending_payment_method_action.pop(user_id, None)
            await message.answer("Payment method action cancelled.")
            return True
        if not value.isdigit():
            await message.answer("Send a valid payment method number, or /cancel.")
            return True
        method_id = int(value)
        methods = await payment_service.list_methods(enabled_only=False)
        if not any(int(method["id"]) == method_id for method in methods):
            await message.answer(f"Payment method #{method_id} was not found. Send a listed method number, or /cancel.")
            return True
        _pending_payment_method_action.pop(user_id, None)
        try:
            changed = await payment_service.set_method_enabled(method_id, action)
        except PaymentError as exc:
            await message.answer(f"Could not update method: {html.escape(str(exc))}")
            return True
        await message.answer(
            f"Payment method <b>#{method_id}</b> " +
            ("enabled." if action else "disabled.") if changed else
            f"Payment method #{method_id} was not found.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Open Payment Operations", callback_data="reply_admin:payments")
            ]]),
        )
        return True

    state = _pending_payment_method_add.get(user_id)
    if not state:
        return False
    value = (message.text or "").strip()
    if value.lower() == "/cancel":
        _pending_payment_method_add.pop(user_id, None)
        await message.answer("Payment method setup cancelled.")
        return True
    parts = [part.strip() for part in value.split("|")]
    if len(parts) != 7 or any(not part for part in parts):
        await message.answer(
            "Please send exactly 7 values separated by |:\n"
            "<code>TOKEN | NETWORK | CHAIN_ID | CONTRACT_ADDRESS | DECIMALS | RPC_URL | EXPLORER_URL</code>",
            parse_mode=ParseMode.HTML,
        )
        return True
    token, network, chain_raw, address, decimals_raw, rpc_url, explorer_url = parts
    try:
        chain_id = int(chain_raw)
        decimals = int(decimals_raw)
        slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in network).strip("_")
        token_slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in token).strip("_")
        code = f"{token_slug}_{slug}_{chain_id}"
        method_id = await payment_service.add_custom_method(
            code=code,
            display_name=f"{token.upper()} · {network}",
            network_name=network,
            chain_id=chain_id,
            token_symbol=token,
            token_address=address,
            token_decimals=decimals,
            rpc_url=rpc_url,
            explorer_url=explorer_url,
        )
    except Exception as exc:
        logger.exception("Payment method creation failed for Super Admin %s", user_id)
        await message.answer(f"Could not add method: {html.escape(str(exc))}")
        return True
    _pending_payment_method_add.pop(user_id, None)
    await message.answer(
        f"Payment method <b>#{method_id}</b> was validated and added enabled.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Open Payment Operations", callback_data="reply_admin:payments")
        ]]),
    )
    return True


@router.callback_query(F.data.startswith("reply_admin:sweep_retry:"))
async def admin_sweep_retry_button(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    payment_id = int(call.data.rsplit(":", 1)[-1])
    await call.answer("Reconciling and retrying sweep…")
    try:
        result = await payment_service.retry_sweep(payment_id)
    except Exception as exc:
        await call.message.answer(f"Sweep retry failed: {html.escape(str(exc))}")
        return
    if str(result.get("purpose") or "credits") == "subscription":
        active = await subscriptions.get_subscription(int(result["telegram_id"]))
        if active:
            await _notify_plan_change(
                call.bot,
                target_id=int(result["telegram_id"]),
                event="subscribed",
                plan_name=str(active.get("plan_name") or active.get("name") or result.get("plan_id") or "Subscription"),
                expires_at=active.get("expires_at"),
            )
            completion_text = (
                "Sweep reconciled and subscription activated. "
                f"<b>{html.escape(str(active.get('current_plan_name') or active.get('plan_name') or active.get('name') or result.get('plan_id') or 'Plan'))}</b>."
            )
        else:
            completion_text = "Sweep reconciled, but the active subscription could not be loaded. Please inspect this payment."
    else:
        completion_text = f"Sweep completed. <b>{int(result['credits']):,} credits</b> credited."
    # Manual recovery sweeps must send the same purchase alerts as a normal
    # Crypto Pay completion. Each notification is independently idempotent.
    if str(result.get("purpose") or "credits") != "subscription":
        try:
            await payment_service.notify_user_for_payment(payment_id, call.bot)
        except Exception:
            logger.exception("[PAYMENT] User purchase alert failed after admin sweep for payment %s", payment_id)
    try:
        await payment_service.notify_admin_for_payment_id(payment_id, call.bot)
    except Exception:
        logger.exception("[PAYMENT] Super Admin purchase alert failed after admin sweep for payment %s", payment_id)
    await call.message.answer(
        completion_text + f"\nTransaction: <code>{html.escape(str(result['sweep_tx_hash']))}</code>",
        parse_mode=ParseMode.HTML,
    )
    await admin_payments_home(call)


@router.callback_query(F.data == "reply_admin:payment_mode")
async def reply_admin_payment_mode(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    enabled = await repository.get_payment_mode()
    try:
        await payment_service.set_payment_mode(not enabled)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    new_state = not enabled
    await call.message.edit_text(
        f"Payment Mode is now {'ON' if new_state else 'OFF'}.\n\n"
        + ("Users need credits for successful replies." if new_state
           else "Users are back on the free beta allowance."),
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )
    await call.answer("Payment mode updated.")




@router.callback_query(F.data == "reply_admin:maintenance_toggle")
async def admin_toggle_maintenance_mode(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    enabled = not await repository.is_maintenance_mode()
    changed = await repository.set_maintenance_mode(enabled)
    if not changed:
        await call.answer("Maintenance mode is already in that state.", show_alert=True)
        return
    task = asyncio.create_task(
        send_maintenance_broadcast(call.bot, enabled=enabled),
        name=f"noyra-maintenance-broadcast-{'on' if enabled else 'off'}",
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    await reply_admin_status(call)


@router.callback_query(F.data == "reply_admin:resume_generation")
async def admin_resume_reply_generation(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    paused = (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true"
    if not paused:
        await call.answer("Reply generation is already running.", show_alert=True)
        return
    await repository.resume_generation()
    if await repository.is_maintenance_mode():
        await call.answer("Provider pause cleared. Maintenance Mode remains ON for regular users; Super Admin can still generate replies.", show_alert=True)
    else:
        broadcast_task = asyncio.create_task(
            send_generation_resumed_broadcast(call.bot),
            name="noyra-generation-resumed-broadcast",
        )
        _background_tasks.add(broadcast_task)
        broadcast_task.add_done_callback(_background_tasks.discard)
        await call.answer("Reply generation resumed. Users are being notified.", show_alert=True)
    await _render_admin_home(call, role="super_admin")



_REPLY_MODE_DETAILS = {
    "basic": ("Basic", "1 credit per successful reply", "AI judge off · 2 generation attempts"),
    "custom": ("Custom", "2 credits per successful reply", "Your saved custom prompt · AI judge off · 2 attempts"),
    "plus": ("Plus", "2 credits per successful reply", "AI judge on · 3 generation attempts · up to 2 batch retry rounds"),
    "ultra": ("Ultra", "3 credits per successful reply", "Full quality-control pipeline and advanced validation"),
}


def _reply_mode_keyboard(current: str, role: str) -> InlineKeyboardMarkup:
    rows = []
    for mode, (label, _price, _detail) in _REPLY_MODE_DETAILS.items():
        marker = " ✓" if mode == current else ""
        rows.append([InlineKeyboardButton(style="success",  text=f"{label}{marker}", callback_data=f"reply_mode:set:{mode}")])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="user_persona:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "reply_mode:open")
async def reply_mode_open(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Your account is unavailable.", show_alert=True)
        return
    mode = await repository.get_creator_reply_mode(call.from_user.id, role)
    lines = ["<b>Choose Reply Mode</b>", ""]
    for key, (label, price, detail) in _REPLY_MODE_DETAILS.items():
        if role == "admin":
            price = f"{ {'basic':1,'custom':1,'plus':1,'ultra':2}[key] } credit(s) per successful reply"
        elif role == "super_admin":
            price = "Free for Super Admin"
        lines.extend([f"<b>{label}</b> · {price}", detail, ""])
    lines.append(f"<b>Selected:</b> {mode.title()}")
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=_reply_mode_keyboard(mode, role))
    await call.answer()


@router.callback_query(F.data.startswith("reply_mode:set:"))
async def reply_mode_set(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Your account is unavailable.", show_alert=True)
        return
    mode = call.data.rsplit(":", 1)[-1].strip().lower()
    if mode not in _REPLY_MODE_DETAILS:
        await call.answer("Invalid reply mode.", show_alert=True)
        return
    if mode == "custom":
        custom_prompt = await repository.get_creator_custom_prompt(call.from_user.id)
        if not custom_prompt or not str(custom_prompt).strip():
            await call.answer(
                "Save your Custom Reply Prompt in My Persona first.",
                show_alert=True,
            )
            return
    await repository.set_creator_reply_mode(call.from_user.id, mode)
    await reply_mode_open(call)



# X Views checkout UI. Live provider submission stays disabled until
# provider routing, price validation, and persistent order tracking are ready.
_X_VIEW_PACKAGES = {1000: 15, 5000: 75, 10000: 150, 20000: 300}
_X_VIEWS_CUSTOM_MIN = 100
_X_VIEWS_CUSTOM_MAX = 20_000_000


def _x_views_credit_cost(quantity: int) -> int:
    quantity = int(quantity)
    if quantity < _X_VIEWS_CUSTOM_MIN or quantity > _X_VIEWS_CUSTOM_MAX:
        raise ValueError("Choose between 100 and 20,000,000 views.")
    return quantity // 50


def _x_views_packages_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="1K Views", callback_data="xviews:package:1000"),
            InlineKeyboardButton(style="success",  text="5K Views", callback_data="xviews:package:5000"),
        ],
        [
            InlineKeyboardButton(style="success",  text="10K Views", callback_data="xviews:package:10000"),
            InlineKeyboardButton(style="success",  text="20K Views", callback_data="xviews:package:20000"),
        ],
        [InlineKeyboardButton(style="success",  text="Custom Views", callback_data="xviews:custom")],
        [
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xviews:orders"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open"),
        ],
    ])


def _x_views_package_keyboard(delivery: str, rate: int) -> InlineKeyboardMarkup:
    packages = {1000: rate, 5000: rate * 5, 10000: rate * 10, 20000: rate * 20}
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="1K Views", callback_data=f"xviews:package:{delivery}:1000"),
            InlineKeyboardButton(style="success",  text="5K Views", callback_data=f"xviews:package:{delivery}:5000"),
        ],
        [
            InlineKeyboardButton(style="success",  text="10K Views", callback_data=f"xviews:package:{delivery}:10000"),
            InlineKeyboardButton(style="success",  text="20K Views", callback_data=f"xviews:package:{delivery}:20000"),
        ],
        [InlineKeyboardButton(style="success",  text="Custom Views", callback_data=f"xviews:custom:{delivery}")],
        [
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xviews:orders"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="xviews:open"),
        ],
    ])


def _x_views_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="xviews:cancel")
    ]])


async def _x_views_capture_input(message: Message) -> bool:
    telegram_id = int(message.from_user.id)
    state = _pending_x_views.get(telegram_id)
    if not state or not message.text:
        return False

    raw = message.text.strip()
    chat_id = int(state["chat_id"])
    message_id = int(state["message_id"])

    async def edit(text: str, markup=None):
        await message.bot.edit_message_text(
            text, chat_id=chat_id, message_id=message_id,
            parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )

    if raw.lower() in {"/cancel", "cancel"}:
        _pending_x_views.pop(telegram_id, None)
        await _delete_durable_x_views_state(telegram_id)
        await edit(
            "<b>X Views checkout cancelled.</b>",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Buy 𝕏 Views", callback_data="xviews:open")
            ]]),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "duration":
        match = re.fullmatch(r"(\d+)\s*(h|hr|hrs|hour|hours|d|day|days)", raw.lower())
        if not match:
            await edit(
                "<b>Invalid delivery duration.</b>\n\nSend a value such as <code>6 hours</code> or <code>2 days</code>.",
                _x_views_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        amount = int(match.group(1))
        unit = match.group(2)
        duration_seconds = amount * (86400 if unit in {"d", "day", "days"} else 3600)
        if not 7200 <= duration_seconds <= 30 * 86400:
            await edit("<b>Duration must be between 2 hours and 30 days.</b>", _x_views_cancel_keyboard())
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["duration_seconds"] = duration_seconds
        state["stage"] = "choose_package"
        await _save_durable_x_views_state(telegram_id, state)
        await edit(
            f"<b>Slow Drip · {html.escape(raw)}</b>\n\nPrice: {int(state.get('rate') or 10)} credits per 1,000 views. Choose a views package or Custom quantity.",
            _x_views_package_keyboard("slow", int(state.get("rate") or await x_views_credits_per_1000(telegram_id, "slow"))),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "quantity":
        if not raw.isdigit():
            await edit(
                "<b>Invalid quantity.</b>\n\nEnter any whole-number quantity between 100 and 20,000,000 views.",
                _x_views_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        quantity = int(raw)
        try:
            if quantity < _X_VIEWS_CUSTOM_MIN or quantity > _X_VIEWS_CUSTOM_MAX:
                raise ValueError("Choose any quantity from 100 to 20,000,000 views.")
            rate = int(state.get("rate") or await x_views_credits_per_1000(telegram_id, str(state.get("delivery") or "quick")))
            cost = (quantity * rate + 999) // 1000
        except ValueError as exc:
            await edit(f"<b>Invalid quantity.</b>\n\n{html.escape(str(exc))}", _x_views_cancel_keyboard())
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state.update({"quantity": quantity, "credits": cost, "stage": "link"})
        await _save_durable_x_views_state(telegram_id, state)
        await edit(
            "<code>Custom Views</code>\n\n"
            f"<code>Quantity: {quantity:,} views</code>\n"
            f"<code>Cost: 💳 {cost:,} credits</code>\n\nSend the X post link you want to promote.",
            _x_views_cancel_keyboard(),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "link":
        match = re.match(
            r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
            raw,
            re.IGNORECASE,
        )
        if not match:
            await edit(
                "<b>Invalid X post link.</b>\n\nSend a public X post URL, such as https://x.com/username/status/123456789.",
                _x_views_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        username, tweet_id = match.group(1), match.group(2)
        canonical_url = f"https://x.com/{username}/status/{tweet_id}"
        state["url"] = canonical_url
        balances = await repository.get_credit_balances(telegram_id)
        available = int(balances.get("purchase_eligible", 0))
        bonus_status = await repository.get_x_views_bonus_status(telegram_id)
        bonus_available = int((bonus_status or {}).get("available_credits", 0))
        quantity = int(state["quantity"])
        cost = int(state["credits"])
        state["stage"] = "confirm"
        await _save_durable_x_views_state(telegram_id, state)
        delivery_label = "Slow Drip" if state.get("delivery") == "slow" else "Quick Drip"
        duration_hours = int(state.get("duration_seconds") or 0) // 3600
        delivery_text = f"{delivery_label} · {duration_hours} hours" if state.get("delivery") == "slow" else delivery_label
        await edit(
            "<code>Confirm X Views</code>\n\n"
            f"<code>Package: {quantity:,} views</code>\n"
            f"<code>Cost: 💳 {cost:,} credits</code>\n\n"
            f"<code>Delivery: {html.escape(delivery_text)}</code>\n\n"
            f"<code>Bonus: {bonus_available:,} X Views credits</code>\n"
            f"<code>Available P•C: {available:,} credits</code>\n\n"
            f"<code>Target:</code> <a href=\"{html.escape(canonical_url, quote=True)}\">Open X post</a>\n\n"
            "<i>Confirm to reserve credits and place your order.</i>",
            InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="Confirm", callback_data="xviews:confirm"),
                    InlineKeyboardButton(style="success",  text="Cancel", callback_data="xviews:cancel"),
                ],
                [InlineKeyboardButton(style="success",  text="← Back", callback_data="xviews:open")],
            ]),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True
    return False


def _x_boost_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="𝕏 Views", callback_data="xviews:open")],
        [
            InlineKeyboardButton(style="success",  text="𝕏 Likes", callback_data="xboost:likes"),
            InlineKeyboardButton(style="success",  text="𝕏 Comment", callback_data="xboost:comment"),
        ],
        [
            InlineKeyboardButton(style="success", text="𝕏 Premium", callback_data="xboost:premium"),
        ],
        [
            InlineKeyboardButton(style="success",  text="𝕏 Repost", callback_data="xboost:repost"),
            InlineKeyboardButton(style="success", text="𝕏 Bookmarks", callback_data="xboost:bookmarks"),
        ],
        [InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")],
    ])


@router.callback_query(F.data == "xboost:open")
async def x_boost_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts.pop(int(call.from_user.id), None)
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    _pending_x_likes.pop(int(call.from_user.id), None)
    _pending_x_comments.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<code>𝕏 Boost</code>\n\n<code>Select the 𝕏 service you want. Boost your 𝕏 with...</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_boost_keyboard(),
    )
    await call.answer()


def _x_comment_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success", text="Random", callback_data="xcomment:random"),
            InlineKeyboardButton(style="success", text="Custom", callback_data="xcomment:custom"),
        ],
        [
            InlineKeyboardButton(style="success", text="My Orders", callback_data="xcomment:orders"),
            InlineKeyboardButton(style="success", text="← Back", callback_data="xboost:open"),
        ],
    ])


@router.callback_query(F.data == "xboost:comment")
async def x_comment_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>𝕏 Comment</code>\n\n<code>What type of Comments do you want?</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_comment_keyboard(),
    )
    await call.answer()


def _x_comment_quantity_keyboard(kind: str) -> InlineKeyboardMarkup:
    amounts = [20, 50, 100, 250] if kind == "random" else [10, 20, 50, 100]
    rows = [
        [InlineKeyboardButton(style="success", text=str(amount), callback_data=f"xcomment:quantity:{kind}:{amount}")
         for amount in amounts[index:index + 2]]
        for index in range(0, len(amounts), 2)
    ]
    rows.extend([
        [InlineKeyboardButton(style="success", text="Custom", callback_data=f"xcomment:custom_amount:{kind}")],
        [
            InlineKeyboardButton(style="success", text="My Orders", callback_data="xcomment:orders"),
            InlineKeyboardButton(style="success", text="← Back", callback_data="xboost:comment"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _x_comment_method_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success", text="With Noyra", callback_data="xcomment:method:noyra"),
            InlineKeyboardButton(style="success", text="Write My Own", callback_data="xcomment:method:own"),
        ],
        [InlineKeyboardButton(style="success", text="Cancel", callback_data="xcomment:cancel")],
    ])


def _x_comment_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Cancel", callback_data="xcomment:cancel")
    ]])


def _x_comment_checkout_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success", text="Confirm", callback_data="xcomment:confirm"),
        InlineKeyboardButton(style="success", text="Cancel", callback_data="xcomment:cancel"),
    ]])


@router.callback_query(F.data == "xcomment:random")
async def x_comment_random(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_comments[int(call.from_user.id)] = {
        "stage": "quantity", "kind": "random",
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<code>Random 𝕏 Comments</code>\n\nChoose a quantity or select Custom.\n"
        "<code>Minimum: 20 · Maximum: 1,000</code>\n"
        "<code>Price: 25 credits per comment</code>",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_quantity_keyboard("random"),
    )
    await call.answer()


@router.callback_query(F.data == "xcomment:custom")
async def x_comment_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_comments[int(call.from_user.id)] = {
        "stage": "quantity", "kind": "custom",
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<code>Custom 𝕏 Comments</code>\n\nChoose a quantity or select Custom.\n"
        "<code>Minimum: 10 · Maximum: 1,000</code>\n"
        "<code>Price: 30 credits per comment</code>",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_quantity_keyboard("custom"),
    )
    await call.answer()


@router.callback_query(F.data == "xcomment:method:noyra")
async def x_comment_method_noyra(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_comments.get(telegram_id) or {}
    if state.get("stage") != "method" or state.get("kind") != "custom":
        await call.answer("Please start a new custom comment order.", show_alert=True)
        return
    role = await role_for(telegram_id)
    reply_mode = await repository.get_creator_reply_mode(telegram_id, role)
    generation_rate = await repository.get_reply_credit_cost(telegram_id, role) if role in {"user", "admin"} else 0
    quantity = int(state.get("quantity") or 0)
    generation_cost = quantity * generation_rate
    provider_cost = quantity * await x_comments.unit_price("custom")
    state.update({
        "method": "noyra", "stage": "link",
        "generation_mode": reply_mode,
        "generation_credit_cost": generation_rate,
    })
    await call.message.edit_text(
        "<code>Custom Comments · With Noyra</code>\n\n"
        f"<code>Reply Mode: {reply_mode.title()}</code>\n"
        f"<code>AI generation: {generation_cost:,} credits</code>\n"
        f"<code>Provider order: {provider_cost:,} credits</code>\n"
        f"<code>Total: {generation_cost + provider_cost:,} credits</code>\n\n"
        "Send the public 𝕏 post link. Noyra will create your comments.",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xcomment:method:own")
async def x_comment_method_own(call: CallbackQuery):
    state = _pending_x_comments.get(int(call.from_user.id)) or {}
    if state.get("stage") != "method" or state.get("kind") != "custom":
        await call.answer("Please start a new custom comment order.", show_alert=True)
        return
    state.update({"method": "own", "stage": "link"})
    await call.message.edit_text(
        "<code>Custom Comments · Write My Own</code>\n\n"
        "Send the public 𝕏 post link. Then send your comments, one per line.\n"
        "<code>Minimum: 10 · Maximum: 1,000</code>\n"
        "<code>Price: 30 credits per comment</code>",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xcomment:quantity:"))
async def x_comment_quantity(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    parts = str(call.data or "").split(":")
    if len(parts) != 4:
        await call.answer("Invalid quantity.", show_alert=True)
        return
    kind = parts[2]
    try:
        quantity = int(parts[3])
    except (TypeError, ValueError):
        await call.answer("Invalid quantity.", show_alert=True)
        return
    if kind not in {"random", "custom"} or not x_comments.minimum(kind) <= quantity <= x_comments.COMMENTS_MAX:
        await call.answer("That quantity is outside the allowed range.", show_alert=True)
        return
    state = _pending_x_comments.get(int(call.from_user.id)) or {}
    if state.get("kind") != kind or state.get("stage") != "quantity":
        await call.answer("Please choose the quantity from the current order menu.", show_alert=True)
        return
    state["quantity"] = quantity
    label = "Random" if kind == "random" else "Custom"
    cost = quantity * await x_comments.unit_price(kind)
    if kind == "custom":
        state["stage"] = "method"
        await call.message.edit_text(
            f"<code>{quantity:,} {label} Comments</code>\n\n"
            f"<code>Cost: {cost:,} credits</code>\n\nHow would you like to prepare your comments?",
            parse_mode=ParseMode.HTML, reply_markup=_x_comment_method_keyboard(),
        )
    else:
        state["stage"] = "link"
        await call.message.edit_text(
            f"<code>{quantity:,} {label} Comments</code>\n\n"
            f"<code>Cost: {cost:,} credits</code>\n\nSend the public 𝕏 post link.",
            parse_mode=ParseMode.HTML, reply_markup=_x_comment_cancel_keyboard(),
        )
    await call.answer()


@router.callback_query(F.data.startswith("xcomment:custom_amount:"))
async def x_comment_custom_amount(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    kind = str(call.data or "").rsplit(":", 1)[-1]
    state = _pending_x_comments.get(int(call.from_user.id)) or {}
    if kind not in {"random", "custom"} or state.get("kind") != kind or state.get("stage") != "quantity":
        await call.answer("Please start a new comment order.", show_alert=True)
        return
    state["stage"] = "quantity_input"
    await call.message.edit_text(
        f"<code>Custom {kind.title()} 𝕏 Comments</code>\n\n"
        "Enter a whole-number quantity.\n"
        f"<code>Minimum: {x_comments.minimum(kind)} · Maximum: {x_comments.COMMENTS_MAX:,}</code>\n"
        f"<code>Price: {await x_comments.unit_price(kind)} credits per comment</code>",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xcomment:cancel")
async def x_comment_cancel(call: CallbackQuery):
    _pending_x_comments.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<b>𝕏 Comment checkout cancelled.</b>",
        parse_mode=ParseMode.HTML, reply_markup=_x_comment_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xcomment:orders")
async def x_comment_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.answer("Loading your orders…")
    try:
        orders = await x_comments.list_orders(int(call.from_user.id), limit=10)
        if not orders:
            body = "<code>My 𝕏 Comment Orders</code>\n\nYou haven't placed any comment orders yet."
        else:
            lines = ["<code>My 𝕏 Comment Orders</code>", ""]
            for order in orders:
                status = str(order.get("status") or "processing").lower()
                provider_id = str(order.get("provider_order_id") or "").strip()
                if provider_id and status in {"processing", "pending", "in_progress", "partial"}:
                    try:
                        result = await rss_client.order_status(provider_id)
                        raw_status = str(result.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_") if isinstance(result, dict) else ""
                        normalized = {"complete":"completed","success":"completed","successful":"completed","finished":"completed","canceled":"cancelled","in_process":"processing","inprogress":"in_progress"}.get(raw_status, raw_status)
                        if normalized in {"completed","processing","pending","in_progress","partial","failed","rejected","cancelled"}:
                            await x_comments.update_order(str(order["id"]), status=normalized, provider_response=result,
                                failure_reason=f"Provider status: {normalized}" if normalized in {"failed","rejected","cancelled"} else None)
                            order["status"] = normalized
                            status = normalized
                    except RssError:
                        pass
                if status in {"failed","rejected","cancelled"}:
                    if await x_comments.refund_order(str(order["id"]), reason=str(order.get("failure_reason") or status)):
                        status = "refunded"
                label = "Custom" if order.get("comment_type") == "custom" else "Random"
                lines.append(
                    f"<b>{label}</b> · <code>{int(order['quantity']):,} comments</code>\n"
                    f"Cost: <code>{int(order['credits']):,} credits</code> · Status: <code>{html.escape(status.title())}</code>\n"
                    f"Order: <code>{str(order['id'])[:8].upper()}</code>"
                )
            body = "\n\n".join(lines)
        await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="Refresh", callback_data="xcomment:orders"),
            InlineKeyboardButton(style="success", text="← Back", callback_data="xboost:comment"),
        ]]))
    except Exception:
        logger.exception("[X_COMMENTS] Could not load comment orders")
        await call.message.edit_text("<b>Could not load your comment orders right now.</b>",
            parse_mode=ParseMode.HTML, reply_markup=_x_comment_keyboard())


@router.callback_query(F.data == "xcomment:confirm")
async def x_comment_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_comments.get(telegram_id) or {}
    if state.get("stage") != "confirm":
        await call.answer("Please start a new comment order.", show_alert=True)
        return
    if await role_for(telegram_id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    kind = str(state["kind"])
    quantity = int(state["quantity"])
    credits = quantity * await x_comments.unit_price(kind)
    order_id = str(uuid.uuid4())
    state["stage"] = "submitting"
    try:
        reserved = await x_comments.reserve_order(
            telegram_id, order_id=order_id, post_url=str(state["url"]),
            comment_type=kind, comments=(state["comments"] if kind == "custom" else [str(quantity)]),
        )
    except Exception:
        logger.exception("[X_COMMENTS] Could not reserve credits for user %s", telegram_id)
        _pending_x_comments.pop(telegram_id, None)
        await call.answer("Could not place the order. Your credits were not changed.", show_alert=True)
        return
    if not reserved:
        _pending_x_comments.pop(telegram_id, None)
        await call.answer("Insufficient purchased credits. Please top up and try again.", show_alert=True)
        return
    _pending_x_comments.pop(telegram_id, None)
    await call.message.edit_text(
        "<code>Submitting your 𝕏 Comment order…</code>\n\n"
        f"<code>Quantity: {quantity:,}</code>\n<code>Credits reserved: {credits:,}</code>",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Submitting order…")
    try:
        response = await rss_client.add_comment_order(
            x_comments.service_id(kind), str(state["url"]), quantity,
            state["comments"] if kind == "custom" else None,
        )
        payload = response if isinstance(response, dict) else {"response": str(response)[:500]}
        provider_id = str(payload.get("order") or payload.get("order_id") or "").strip()
        if not provider_id:
            await x_comments.update_order(order_id, status="checking", provider_response=payload,
                failure_reason="RSS did not return an order ID; manual verification required.")
            kind_label = "Custom" if kind == "custom" else "Random"
            await _notify_super_admin_new_order(
                call.bot, username=call.from_user.username,
                service=f"X {kind_label} Comments", order_id=order_id,
                post_url=str(state["url"]), quantity=quantity, unit="comments",
                credits=credits, status="Manual verification required",
            )
            for admin_id in get_settings().super_admin_ids:
                try:
                    await call.bot.send_message(int(admin_id),
                        "<b>𝕏 Comment order needs manual verification</b>\n\n"
                        f"Order: <code>{order_id[:8].upper()}</code>\nCustomer ID: <code>{telegram_id}</code>\n"
                        "Credits remain reserved. Do not submit a replacement.",
                        parse_mode=ParseMode.HTML)
                except Exception:
                    logger.exception("[X_COMMENTS] Could not alert Super Admin")
            await call.message.answer("<b>Your order is being verified.</b> Credits remain reserved; please do not submit it again.", parse_mode=ParseMode.HTML)
            return
        await x_comments.update_order(order_id, status="processing", provider_order_id=provider_id, provider_response=payload)
        kind_label = "Custom" if kind == "custom" else "Random"
        await _notify_super_admin_new_order(
            call.bot,
            username=call.from_user.username,
            service=f"X {kind_label} Comments",
            order_id=order_id,
            post_url=str(state["url"]),
            quantity=quantity,
            unit="comments",
            credits=credits,
            status="Processing",
        )
        body = (
            f"<code>𝕏 {kind_label} Comment Order Submitted</code>\n\n"
            "Your order has been successfully submitted!\n\n"
            f"<code>Post:</code> <a href=\"{html.escape(str(state['url']), quote=True)}\">Open 𝕏 post</a>\n"
            f"<code>Order ID: {order_id[:8].upper()}</code>\n"
            f"<code>Quantity: {quantity:,} comments</code>\n"
            f"<code>Credits used: {credits:,}</code>\n"
            "<code>Status: Processing</code>"
        )
        await call.message.edit_text(body, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success", text="My Orders", callback_data="xcomment:orders"),
            ]]), disable_web_page_preview=True)
    except RssError as exc:
        if exc.uncertain:
            await x_comments.update_order(order_id, status="checking",
                provider_response={"submission":"uncertain","message":str(exc)[:300]},
                failure_reason="RSS submission outcome is uncertain; manual verification required.")
            kind_label = "Custom" if kind == "custom" else "Random"
            await _notify_super_admin_new_order(
                call.bot, username=call.from_user.username,
                service=f"X {kind_label} Comments", order_id=order_id,
                post_url=str(state["url"]), quantity=quantity, unit="comments",
                credits=credits, status="Manual verification required",
            )
            for admin_id in get_settings().super_admin_ids:
                try:
                    await call.bot.send_message(int(admin_id),
                        "<b>𝕏 Comment submission needs verification</b>\n\n"
                        f"Order: <code>{order_id[:8].upper()}</code>\nCustomer ID: <code>{telegram_id}</code>\n"
                        f"Reason: {html.escape(str(exc)[:350])}\nCredits remain reserved.",
                        parse_mode=ParseMode.HTML)
                except Exception:
                    logger.exception("[X_COMMENTS] Could not alert Super Admin")
            await call.message.answer("Submission is being verified. Your credits remain reserved; please don't retry yet.")
        else:
            await x_comments.update_order(order_id, status="failed", provider_response={"error":str(exc)[:300]}, failure_reason=str(exc)[:300])
            await x_comments.refund_order(order_id, reason=str(exc))
            await call.message.edit_text(
                "<code>𝕏 Comment Order Failed</code>\n\n"
                f"<code>{credits:,} credits refunded</code>\nYour credits have been returned.",
                parse_mode=ParseMode.HTML, reply_markup=_x_comment_keyboard())
    except Exception:
        logger.exception("[X_COMMENTS] Unexpected submission error for %s", order_id[:8])
        await x_comments.update_order(order_id, status="checking",
            provider_response={"submission":"unexpected_error"},
            failure_reason="Unexpected submission error; manual verification required.")
        await call.message.answer("Your order needs verification. Credits remain reserved; please do not retry.")


async def _x_comment_capture_input(message: Message) -> bool:
    if not message.from_user or not message.text:
        return False
    telegram_id = int(message.from_user.id)
    state = _pending_x_comments.get(telegram_id)
    if not state:
        return False
    raw = message.text.strip()
    chat_id, prompt_id = int(state["chat_id"]), int(state["message_id"])

    async def edit(body: str, markup=None):
        await message.bot.edit_message_text(
            body, chat_id=chat_id, message_id=prompt_id,
            parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )

    if raw.lower() in {"/cancel", "cancel"}:
        _pending_x_comments.pop(telegram_id, None)
        await edit("<b>𝕏 Comment checkout cancelled.</b>", _x_comment_keyboard())
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") in {"quantity", "quantity_input"}:
        kind = str(state.get("kind") or "random")
        minimum = x_comments.minimum(kind)
        if not raw.isdigit() or not minimum <= int(raw) <= x_comments.COMMENTS_MAX:
            await edit(
                f"<b>Invalid quantity.</b>\n\nEnter a whole number from {minimum:,} to {x_comments.COMMENTS_MAX:,}.",
                _x_comment_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        quantity = int(raw)
        state["quantity"] = quantity
        label = "Random" if kind == "random" else "Custom"
        cost = quantity * await x_comments.unit_price(kind)
        if kind == "custom":
            state["stage"] = "method"
            await edit(
                f"<b>{quantity:,} {label} Comments</b>\n\n"
                f"Cost: <b>{cost:,} credits</b>\n\nHow would you like to prepare your comments?",
                _x_comment_method_keyboard(),
            )
        else:
            state["stage"] = "link"
            await edit(
                f"<b>{quantity:,} {label} Comments</b>\n\n"
                f"Cost: <b>{cost:,} credits</b>\n\nSend the public 𝕏 post link.",
                _x_comment_cancel_keyboard(),
            )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "link":
        match = re.match(
            r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
            raw, re.IGNORECASE,
        )
        if not match:
            await edit(
                "<b>Invalid 𝕏 post link.</b>\n\nSend a public x.com or twitter.com status link.",
                _x_comment_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["url"] = f"https://x.com/{match.group(1)}/status/{match.group(2)}"

        if state.get("kind") == "custom" and state.get("method") == "noyra":
            quantity = int(state.get("quantity") or 0)
            role = await role_for(telegram_id)
            try:
                if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                    raise RuntimeError("Reply generation is temporarily unavailable during maintenance.")

                payment_mode = role in {"user", "admin"}
                reply_mode = await repository.get_creator_reply_mode(telegram_id, role)
                generation_credit_cost = await repository.get_reply_credit_cost(telegram_id, role) if payment_mode else 0
                generation_credits = quantity * generation_credit_cost
                unlimited = await repository.has_unlimited_generation_access(telegram_id)
                if payment_mode and not unlimited:
                    available = await repository.get_credit_balance(telegram_id)
                    if available < generation_credits:
                        raise RuntimeError(
                            f"This request needs {generation_credits:,} AI-generation credits "
                            f"({reply_mode.title()} mode: {generation_credit_cost} per comment), "
                            f"but your balance is {available:,}. No comments were generated."
                        )

                await edit(
                    "<code>Noyra is creating your comments…</code>\n\n"
                    f"<code>Progress: 0/{quantity:,}</code>",
                    _x_comment_cancel_keyboard(),
                )
                resolved = await resolve_input(state["url"], role=role)
                if not isinstance(resolved, ResolvedTweet):
                    raise RuntimeError(str(resolved or "Noyra could not read that public 𝕏 post."))

                semaphore = asyncio.Semaphore(1)
                generated_replies: list[GeneratedReply] = []
                async with _generation_lock(telegram_id):
                    if payment_mode and not unlimited:
                        available = await repository.get_credit_balance(telegram_id)
                        if available < generation_credits:
                            raise RuntimeError(
                                f"This request needs {generation_credits:,} AI-generation credits, "
                                f"but your available balance is {available:,}. No comments were generated."
                            )
                    async with _typing_action(message.bot, chat_id):
                        for offset in range(0, quantity, 10):
                            batch_size = min(10, quantity - offset)
                            for _ in range(batch_size):
                                if _pending_x_comments.get(telegram_id) is not state:
                                    return True
                                try:
                                    async with semaphore:
                                        generated = await generate_reply(
                                            telegram_id=telegram_id,
                                            tweet=resolved.as_dict(),
                                            role=role,
                                        )
                                except Exception as exc:
                                    raise RuntimeError(
                                        f"Noyra could not finish generating the comments: {exc}"
                                    ) from exc
                                if _pending_x_comments.get(telegram_id) is not state:
                                    return True
                                generated_replies.append(generated)
                                await edit(
                                    "<code>Noyra is creating your comments…</code>\n\n"
                                    f"<code>Progress: {len(generated_replies):,}/{quantity:,}</code>",
                                    _x_comment_cancel_keyboard(),
                                )

                    if len(generated_replies) != quantity:
                        raise RuntimeError("Noyra did not return the full number of comments.")

                    if payment_mode:
                        for generated in generated_replies:
                            charged = await repository.debit_credits(
                                telegram_id,
                                generation_credit_cost,
                                reference=f"reply:{generated.request_id}",
                            )
                            if not charged:
                                logger.error(
                                    "[X_COMMENTS] Generated comment could not be debited "
                                    "user=%s request=%s credits=%s",
                                    telegram_id, generated.request_id, generation_credit_cost,
                                )

                generated_comments = [str(item.text).strip() for item in generated_replies]
                state["comments"] = generated_comments
                state["generation_mode"] = reply_mode
                state["generation_credit_cost"] = generation_credit_cost
                state["generation_credits"] = generation_credits
                state["stage"] = "confirm"
                provider_credits = quantity * await x_comments.unit_price("custom")
                total_credits = generation_credits + provider_credits
                preview = "\n".join(
                    f"• {html.escape(line[:100])}" for line in generated_comments[:3]
                )
                if quantity > 3:
                    preview += f"\n… and {quantity - 3:,} more"
                await edit(
                    "<code>Confirm Custom 𝕏 Comment Order</code>\n\n"
                    f"<code>Quantity: {quantity:,} comments</code>\n"
                    f"<code>AI generation ({reply_mode.title()}): {generation_credits:,} credits</code>\n"
                    f"<code>Provider order: {provider_credits:,} credits</code>\n"
                    f"<code>Total: {total_credits:,} credits</code>\n"
                    f'<code>Target:</code> <a href="{html.escape(state["url"], quote=True)}">Open 𝕏 post</a>\n\n'
                    "<b>Noyra-generated preview</b>\n"
                    + preview
                    + "\n\nAI generation has been charged. Confirm to reserve provider credits and submit.",
                    _x_comment_checkout_keyboard(),
                )
            except Exception as exc:
                logger.exception(
                    "[X_COMMENTS] Noyra comment generation failed for user %s", telegram_id
                )
                state["stage"] = "link"
                await edit(
                    "<b>Noyra couldn't finish generating your comments.</b>\n\n"
                    f"{html.escape(str(exc)[:300])}\n\n"
                    "Send the public 𝕏 post link again to retry.",
                    _x_comment_cancel_keyboard(),
                )
        elif state.get("kind") == "custom":
            state["stage"] = "comments"
            await edit(
                "<code>Custom 𝕏 Comments · Write My Own</code>\n\n"
                "Send your comments, one per line.\n"
                "<code>Minimum: 10 · Maximum: 1,000</code>",
                _x_comment_cancel_keyboard(),
            )
        else:
            state["stage"] = "confirm"
            quantity = int(state["quantity"])
            credits = quantity * await x_comments.unit_price("random")
            await edit(
                "<code>Confirm Random 𝕏 Comment Order</code>\n\n"
                f"<code>Quantity: {quantity:,} comments</code>\n"
                f"<code>Cost: {credits:,} credits</code>\n"
                f"<code>Target:</code> <a href=\"{html.escape(state['url'], quote=True)}\">Open 𝕏 post</a>\n\n"
                "Confirm to reserve credits and submit.",
                _x_comment_checkout_keyboard(),
            )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "comments":
        comments = [line.strip() for line in raw.splitlines() if line.strip()]
        if not x_comments.CUSTOM_MIN <= len(comments) <= x_comments.COMMENTS_MAX:
            await edit(
                f"<b>Invalid comment count: {len(comments)}.</b>\n\n"
                "Send between 10 and 1,000 non-empty lines, one comment per line.",
                _x_comment_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        if any(len(line) > 500 for line in comments):
            await edit(
                "<b>One or more comments are too long.</b>\n\nKeep each comment under 500 characters.",
                _x_comment_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["comments"] = comments
        state["quantity"] = len(comments)
        state["stage"] = "confirm"
        credits = len(comments) * await x_comments.unit_price("custom")
        preview = "\n".join(f"• {html.escape(line[:100])}" for line in comments[:5])
        if len(comments) > 5:
            preview += f"\n… and {len(comments) - 5:,} more"
        await edit(
            "<code>Confirm Custom 𝕏 Comment Order</code>\n\n"
            f"<code>Quantity: {len(comments):,} comments</code>\n"
            f"<code>Cost: {credits:,} credits</code>\n"
            f"<code>Target:</code> <a href=\"{html.escape(state['url'], quote=True)}\">Open 𝕏 post</a>\n\n"
            f"<b>Preview</b>\n{preview}\n\nConfirm to reserve credits and submit.",
            _x_comment_checkout_keyboard(),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True
    return False


async def _notify_bookmarks_manual_review(bot, order_id: str, telegram_id: int, reason: str) -> None:
    notice = (
        "<b>𝕏 Bookmarks order needs manual provider verification</b>\n\n"
        f"Order: <code>{html.escape(order_id[:8].upper())}</code>\n"
        f"Customer ID: <code>{int(telegram_id)}</code>\n"
        f"Reason: {html.escape(str(reason)[:500])}\n\n"
        "Credits remain reserved. Do not submit a replacement until the provider confirms the original result."
    )
    for admin_id in get_settings().super_admin_ids:
        try:
            await bot.send_message(int(admin_id), notice, parse_mode=ParseMode.HTML)
        except Exception:
            logger.exception("[X_BOOKMARKS] Could not alert Super Admin %s", admin_id)


def _x_bookmarks_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="10", callback_data="xbookmarks:quantity:10"),
            InlineKeyboardButton(style="success",  text="25", callback_data="xbookmarks:quantity:25"),
        ],
        [
            InlineKeyboardButton(style="success",  text="50", callback_data="xbookmarks:quantity:50"),
            InlineKeyboardButton(style="success",  text="100", callback_data="xbookmarks:quantity:100"),
        ],
        [InlineKeyboardButton(style="success",  text="Custom", callback_data="xbookmarks:custom")],
        [
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xbookmarks:orders"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
        ],
    ])


def _x_bookmarks_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="xbookmarks:cancel")
    ]])


@router.callback_query(F.data == "xboost:bookmarks")
async def x_bookmarks_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts.pop(int(call.from_user.id), None)
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    _pending_x_likes.pop(int(call.from_user.id), None)
    bookmarks_rate = await x_service_credits_per_unit(int(call.from_user.id), "bookmarks")
    await call.message.edit_text(
        "<code>𝕏 Bookmarks</code>\n\nChoose how many bookmarks you want.\n"
        f"<code>Price: 💳 {bookmarks_rate} credits per bookmark · Minimum: 10</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_bookmarks_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xbookmarks:quantity:"))
async def x_bookmarks_quantity(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    try:
        quantity = int(call.data.rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        await call.answer("Invalid quantity.", show_alert=True)
        return
    if not x_bookmarks.BOOKMARKS_MIN <= quantity <= x_bookmarks.BOOKMARKS_MAX:
        await call.answer("Choose between 10 and 2,500 bookmarks.", show_alert=True)
        return
    _pending_x_bookmarks[int(call.from_user.id)] = {
        "stage": "link", "quantity": quantity, "credits": quantity * await x_service_credits_per_unit(int(call.from_user.id), "bookmarks"),
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        f"<code>{quantity:,} 𝕏 Bookmarks</code>\n\n"
        f"<code>Cost: 💳 {int(_pending_x_bookmarks[int(call.from_user.id)]['credits']):,} credits</code>\n\n"
        "Send the public 𝕏 post link you want to receive bookmarks.",
        parse_mode=ParseMode.HTML, reply_markup=_x_bookmarks_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xbookmarks:custom")
async def x_bookmarks_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_bookmarks[int(call.from_user.id)] = {
        "stage": "quantity", "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<code>Custom 𝕏 Bookmarks</code>\n\nEnter a whole-number quantity.\n"
        "<code>Minimum: 10 · Maximum: 2,500</code>\n"
        f"<code>Price: {await x_service_credits_per_unit(int(call.from_user.id), 'bookmarks')} credits per bookmark</code>.",
        parse_mode=ParseMode.HTML, reply_markup=_x_bookmarks_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xbookmarks:cancel")
async def x_bookmarks_cancel(call: CallbackQuery):
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<b>𝕏 Bookmarks checkout cancelled.</b>",
        parse_mode=ParseMode.HTML, reply_markup=_x_bookmarks_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xbookmarks:confirm")
async def x_bookmarks_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_bookmarks.get(telegram_id) or {}
    if state.get("stage") == "maintenance":
        await call.answer(state.get("maintenance_message") or "Bookmarks service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
        return
    if state.get("stage") != "confirm":
        await call.answer("Please start a new bookmarks order.", show_alert=True)
        return
    if await role_for(telegram_id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return

    state["stage"] = "submitting"
    order_id = str(uuid.uuid4())
    quantity = int(state["quantity"])
    credits = quantity * await x_service_credits_per_unit(telegram_id, "bookmarks")
    try:
        reserved = await x_bookmarks.reserve_order(
            telegram_id, order_id=order_id, post_url=str(state["url"]),
            quantity=quantity, credits=credits,
            message_chat_id=int(call.message.chat.id),
            message_id=int(call.message.message_id),
        )
    except x_bookmarks.DuplicateActiveOrderError as exc:
        _pending_x_bookmarks.pop(telegram_id, None)
        own_order = exc.owner_telegram_id == int(telegram_id)
        owner_text = (
            "Your existing X Bookmarks order for this post is still Processing or has bookmarks remaining."
            if own_order else
            "This post already has an X Bookmarks order that is still Processing or has bookmarks remaining."
        )
        await call.message.edit_text(
            "<code>𝕏 Bookmarks Order Already Processing</code>\n\n"
            + owner_text + "\n\n"
            "Please wait until that order is completed before placing another X Bookmarks order.\n\n"
            "Your credits were not deducted for this attempt.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        await call.answer("Existing X Bookmarks order is still active.")
        return
    except Exception:
        logger.exception("[X_BOOKMARKS] Could not reserve credits for user %s", telegram_id)
        _pending_x_bookmarks.pop(telegram_id, None)
        await call.answer("Could not place the order. Your credits were not changed.", show_alert=True)
        return
    if not reserved:
        _pending_x_bookmarks.pop(telegram_id, None)
        await call.answer("Insufficient purchased credits. Please top up and try again.", show_alert=True)
        return

    _pending_x_bookmarks.pop(telegram_id, None)
    await call.message.edit_text(
        "<code>Submitting your 𝕏 Bookmarks order…</code>\n\n"
        f"<code>Quantity: {quantity:,}</code>\n<code>Credits reserved: {credits:,}</code>",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Submitting order…")
    try:
        response = await the_owlet_client.add_order(
            x_bookmarks.BOOKMARKS_SERVICE_ID, str(state["url"]), quantity,
        )
        payload = response if isinstance(response, dict) else {"response": str(response)[:500]}
        provider_id = str(payload.get("order") or payload.get("order_id") or "").strip()
        if not provider_id:
            await x_bookmarks.update_order(
                order_id, status="checking", provider_response=payload,
                failure_reason="Provider response did not include an order ID; manual reconciliation required.",
            )
            await _notify_bookmarks_manual_review(call.bot, order_id, telegram_id, "Provider response did not include an order ID")
            await call.message.answer(
                "<b>Order received for verification.</b>\n\n"
                "The provider did not return an order ID. Your credits remain reserved while we verify the submission. "
                "Please do not submit the same order again. Support has been notified.",
                parse_mode=ParseMode.HTML,
            )
            return
        await x_bookmarks.update_order(
            order_id, status="processing", provider_order_id=provider_id,
            provider_response=payload,
        )
        await _notify_super_admin_new_order(
            call.bot, username=call.from_user.username, service="𝕏 Bookmarks",
            order_id=order_id, post_url=str(state["url"]), quantity=quantity,
            unit="bookmarks", credits=credits,
        )
        submitted_body = (
            "<code>𝕏 Bookmarks Order Submitted</code>\n\n"
            "Your order has been successfully submitted!\n\n"
            f"<code>Post:</code> <a href='{html.escape(str(state['url']), quote=True)}'>Open 𝕏 post</a>\n"
            f"<code>Order ID: {html.escape(order_id[:8].upper())}</code>\n\n"
            f"<code>Quantity: {quantity:,} bookmarks</code>\n"
            f"<code>Credits used: 💳 {credits:,} credits</code>\n\n"
            "<code>Order Status: Processing</code>\n\n"
            "<code>You can place another order for same link when this Completed.</code>"
        )
        order_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xbookmarks:orders"),
        ]])
        try:
            await call.message.edit_text(
                submitted_body, parse_mode=ParseMode.HTML, reply_markup=order_keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("[BOOKMARKS] Could not edit original submitted-order message; sending fallback")
            try:
                await call.bot.send_message(
                    telegram_id, submitted_body, parse_mode=ParseMode.HTML,
                    reply_markup=order_keyboard, disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[BOOKMARKS] Could not send submitted-order fallback")
    except TheOwletError as exc:
        if exc.uncertain:
            await x_bookmarks.update_order(
                order_id, status="checking",
                provider_response={"submission":"uncertain","message":str(exc)[:300]},
                failure_reason="Provider submission outcome is uncertain; manual reconciliation required.",
            )
            await _notify_bookmarks_manual_review(call.bot, order_id, telegram_id, str(exc))
            await call.message.answer(
                "<b>Submission is being verified.</b>\n\n"
                "The provider connection ended before confirmation. Your credits remain reserved to prevent a duplicate charge. "
                "Please do not place this order again; support will verify its status.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await x_bookmarks.update_order(
                order_id, status="failed",
                provider_response={"error":str(exc)[:300]}, failure_reason=str(exc)[:300],
            )
            refunded = await x_bookmarks.refund_order(order_id, reason=str(exc))
            if refunded:
                state["stage"] = "maintenance"
                state["maintenance_message"] = "Bookmarks service is temporarily under maintenance right now. Your credits and balance were unchanged."
                _pending_x_bookmarks[telegram_id] = state
                try:
                    await call.message.edit_text(
                        "<code>Bookmarks service is temporarily under maintenance right now. Your credits and balance were unchanged.</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="Check Again", callback_data="xbookmarks:confirm")
                        ]]),
                    )
                except Exception:
                    logger.exception("[BOOKMARKS] Could not restore maintenance message")
                await call.answer("Bookmarks service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
                return
            if refunded:
                failure_body = (
                    "<code>𝕏 Bookmarks Order Failed</code>\n\n"
                    "Unfortunately, your bookmarks order could not be completed.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Quantity: {quantity:,} bookmarks</code>\n"
                    f"<code>Order cost: 💳 {credits:,} credits</code>\n\n"
                    f"<code>💳 {credits:,} credits refunded</code>\n"
                    "Your credits have been returned to your balance."
                )
            else:
                failure_body = (
                    "<code>𝕏 Bookmarks Refund Update</code>\n\n"
                    "Your order failed, but we couldn't automatically confirm the refund.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Refund amount: 💳 {credits:,} credits</code>\n\n"
                    "<code>Under review</code>\n"
                    "Our team has been notified. Your refund is being reviewed. Please contact support if needed."
                )
            failure_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Orders", callback_data="xbookmarks:orders"),
            ]])
            try:
                await call.message.edit_text(
                    failure_body, parse_mode=ParseMode.HTML, reply_markup=failure_keyboard,
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[BOOKMARKS] Could not edit original failed-order message; sending fallback")
                try:
                    await call.bot.send_message(
                        telegram_id, failure_body, parse_mode=ParseMode.HTML,
                        reply_markup=failure_keyboard, disable_web_page_preview=True,
                    )
                except Exception:
                    logger.exception("[BOOKMARKS] Could not send failed-order fallback")
            await x_bookmarks.mark_failure_notified(order_id)
    except Exception:
        logger.exception("[X_BOOKMARKS] Unexpected submission error for order %s", order_id[:8])
        await x_bookmarks.update_order(
            order_id, status="checking",
            provider_response={"submission":"unexpected_error"},
            failure_reason="Unexpected submission error; manual reconciliation required.",
        )
        await _notify_bookmarks_manual_review(call.bot, order_id, telegram_id, "Unexpected provider submission error")
        await call.message.answer(
            "<b>Order status needs verification.</b>\n\n"
            "Your credits remain reserved. Please do not retry the same order while we check with the provider.",
            parse_mode=ParseMode.HTML,
        )

async def _render_x_service_orders(call: CallbackQuery, service: str, order_filter: str, *, page: int = 0):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return

    # Callbacks pass the full service namespace (xrepost/xbookmarks). Normalize
    # it once and reject unknown values so one service can never fall through
    # to the other service's order table.
    service_key = str(service or "").strip().lower()
    if service_key in {"repost", "xrepost"}:
        module = x_repost
        service_key = "xrepost"
        service_name = "𝕏 Repost"
        unit_name = "reposts"
        buy_again = "repost"
    elif service_key in {"bookmarks", "xbookmarks"}:
        module = x_bookmarks
        service_key = "xbookmarks"
        service_name = "𝕏 Bookmarks"
        unit_name = "bookmarks"
        buy_again = "bookmarks"
    elif service_key in {"likes", "xlikes"}:
        module = x_likes
        service_key = "xlikes"
        service_name = "𝕏 Likes"
        unit_name = "likes"
        buy_again = "likes"
    else:
        await call.answer("Unknown order service.", show_alert=True)
        return

    telegram_id = int(call.from_user.id)
    orders = await module.list_orders(telegram_id, limit=10000)
    completed_statuses = {"completed", "refunded"}
    matching = [
        order for order in orders
        if (str(order.get("status") or "unknown").strip().lower() in completed_statuses)
        == (order_filter == "completed")
    ]
    page_size = 5
    total_pages = max(1, (len(matching) + page_size - 1) // page_size)
    page = min(max(0, int(page)), total_pages - 1)
    page_items = matching[page * page_size:(page + 1) * page_size]
    heading = "Completed Orders" if order_filter == "completed" else "Processing Orders"
    lines = [f"<code>{service_name} {heading} · Page {page + 1}/{total_pages}</code>"]
    for order in page_items:
        status = str(order.get("status") or "unknown").replace("_", " ").title()
        lines.append(
            f"\n<code>Order ID: {html.escape(str(order['id'])[:8].upper())}</code>\n"
            f"<code>Quantity: {int(order['quantity']):,} {unit_name}</code>\n"
            f"<code>Credits: 💳 {int(order['credits']):,}</code>\n"
            f"<code>Status: {html.escape(status)}</code>"
        )
    if not page_items:
        lines.extend(["", "No completed orders yet." if order_filter == "completed" else "No orders in progress."])
    keyboard_rows = []
    if total_pages > 1:
        keyboard_rows.append([
            InlineKeyboardButton(style="primary",  text="← Prev", callback_data=f"{service_key}:orders:{order_filter}:{max(0, page - 1)}"),
            InlineKeyboardButton(style="primary",  text="Next →", callback_data=f"{service_key}:orders:{order_filter}:{min(total_pages - 1, page + 1)}"),
        ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="← Back to My Orders", callback_data=f"{service_key}:orders")
    ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="Buy Again", callback_data=f"xboost:{buy_again}"),
        InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
    ])
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows))
    await call.answer()


@router.callback_query(F.data == "xbookmarks:orders")
async def x_bookmarks_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>Select the order you wanna check.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Processing Orders", callback_data="xbookmarks:orders:processing"),
                InlineKeyboardButton(style="success",  text="Completed Orders", callback_data="xbookmarks:orders:completed"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:bookmarks")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "xrepost:orders")
async def x_repost_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>Select the order you wanna check.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Processing Orders", callback_data="xrepost:orders:processing"),
                InlineKeyboardButton(style="success",  text="Completed Orders", callback_data="xrepost:orders:completed"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:repost")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xbookmarks:orders:"))
async def x_bookmarks_orders_filter(call: CallbackQuery):
    parts = call.data.split(":")
    order_filter = parts[2].lower() if len(parts) > 2 else ""
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except (TypeError, ValueError):
        page = 0
    if order_filter not in {"processing", "completed"}:
        await call.answer("Unknown order category.", show_alert=True)
        return
    await _render_x_service_orders(call, "xbookmarks", order_filter, page=page)


@router.callback_query(F.data.startswith("xrepost:orders:"))
async def x_repost_orders_filter(call: CallbackQuery):
    parts = call.data.split(":")
    order_filter = parts[2].lower() if len(parts) > 2 else ""
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except (TypeError, ValueError):
        page = 0
    if order_filter not in {"processing", "completed"}:
        await call.answer("Unknown order category.", show_alert=True)
        return
    await _render_x_service_orders(call, "xrepost", order_filter, page=page)


async def _x_bookmarks_capture_input(message: Message) -> bool:
    if not message.from_user or not message.text:
        return False
    telegram_id = int(message.from_user.id)
    state = _pending_x_bookmarks.get(telegram_id)
    if not state:
        return False
    raw = message.text.strip()
    chat_id, message_id = int(state["chat_id"]), int(state["message_id"])

    async def edit(body: str, markup=None):
        await message.bot.edit_message_text(
            body, chat_id=chat_id, message_id=message_id,
            parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )

    if raw.lower() in {"/cancel", "cancel"}:
        _pending_x_bookmarks.pop(telegram_id, None)
        await edit("<b>𝕏 Bookmarks checkout cancelled.</b>", _x_bookmarks_keyboard())
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "quantity":
        if not raw.isdigit() or not x_bookmarks.BOOKMARKS_MIN <= int(raw) <= x_bookmarks.BOOKMARKS_MAX:
            await edit(
                "<b>Invalid quantity.</b>\n\nEnter a whole number from 10 to 2,500.",
                _x_bookmarks_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        quantity = int(raw)
        bookmarks_rate = await x_service_credits_per_unit(telegram_id, "bookmarks")
        state.update({"quantity":quantity,"credits":quantity*bookmarks_rate,"stage":"link"})
        await edit(
            f"<b>{quantity:,} 𝕏 Bookmarks</b>\n\nCost: <b>💳 {int(state['credits']):,} credits</b>\n\n"
            "Send the public 𝕏 post link you want to receive bookmarks.",
            _x_bookmarks_cancel_keyboard(),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "link":
        match = re.match(
            r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
            raw, re.IGNORECASE,
        )
        if not match:
            await edit(
                "<b>Invalid 𝕏 post link.</b>\n\nSend a public link in the format https://x.com/username/status/123456.",
                _x_bookmarks_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["url"] = f"https://x.com/{match.group(1)}/status/{match.group(2)}"
        state["stage"] = "confirm"
        await edit(
            "<code>Confirm 𝕏 Bookmarks Order</code>\n\n"
            f"<code>Quantity: {int(state['quantity']):,} bookmarks</code>\n"
            f"<code>Cost: 💳 {int(state['credits']):,} credits</code>\n"
            f"<code>Target:</code> <a href=\"{html.escape(state['url'], quote=True)}\">Open 𝕏 post</a>\n\n"
            "Confirm to reserve credits and submit your order.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Confirm", callback_data="xbookmarks:confirm"),
                InlineKeyboardButton(style="success",  text="Cancel", callback_data="xbookmarks:cancel"),
            ]]),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True
    return False


def _x_likes_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="15", callback_data="xlikes:quantity:15"),
            InlineKeyboardButton(style="success",  text="25", callback_data="xlikes:quantity:25"),
        ],
        [
            InlineKeyboardButton(style="success",  text="50", callback_data="xlikes:quantity:50"),
            InlineKeyboardButton(style="success",  text="100", callback_data="xlikes:quantity:100"),
        ],
        [InlineKeyboardButton(style="success",  text="Custom", callback_data="xlikes:custom")],
        [
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xlikes:orders"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
        ],
    ])


def _x_likes_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="xlikes:cancel")
    ]])


@router.callback_query(F.data == "xboost:likes")
async def x_likes_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts.pop(int(call.from_user.id), None)
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    _pending_x_likes.pop(int(call.from_user.id), None)
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    likes_rate = await x_service_rate(int(call.from_user.id), "likes")
    await call.message.edit_text(
        "<code>𝕏 Likes</code>\n\nChoose how many likes you want.\n"
        f"<code>Price: {likes_rate.normalize()} credits per like · Minimum: 15 · Maximum: 1,500</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_likes_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xlikes:quantity:"))
async def x_likes_quantity(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    try:
        quantity = int(call.data.rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        await call.answer("Invalid quantity.", show_alert=True)
        return
    if not x_likes.LIKES_MIN <= quantity <= x_likes.LIKES_MAX:
        await call.answer("Choose between 15 and 1,500 likes.", show_alert=True)
        return
    _pending_x_likes[int(call.from_user.id)] = {
        "stage": "link", "quantity": quantity, "credits": await x_service_total_credits(int(call.from_user.id), "likes", quantity),
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        f"<code>{quantity:,} 𝕏 Likes</code>\n\n"
        f"<code>Price: {(await x_service_rate(int(call.from_user.id), 'likes')).normalize()} credits per like · Total: 💳 {int(_pending_x_likes[int(call.from_user.id)]['credits']):,} credits</code>\n\n"
        "Send the public 𝕏 post link you want to receive likes.",
        parse_mode=ParseMode.HTML, reply_markup=_x_likes_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xlikes:custom")
async def x_likes_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_likes[int(call.from_user.id)] = {
        "stage": "quantity", "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<code>Custom 𝕏 Likes</code>\n\nEnter a whole-number quantity.\n"
        "<code>Minimum: 15 · Maximum: 1,500</code>\n"
        f"<code>Price: {await x_service_credits_per_unit(int(call.from_user.id), 'likes')} credits per like</code>.",
        parse_mode=ParseMode.HTML, reply_markup=_x_likes_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xlikes:cancel")
async def x_likes_cancel(call: CallbackQuery):
    _pending_x_likes.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<b>𝕏 Likes checkout cancelled.</b>",
        parse_mode=ParseMode.HTML, reply_markup=_x_likes_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xlikes:confirm")
async def x_likes_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_likes.get(telegram_id) or {}
    if state.get("stage") == "maintenance":
        await call.answer(state.get("maintenance_message") or "Likes service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
        return
    if state.get("stage") != "confirm":
        await call.answer("Please start a new likes order.", show_alert=True)
        return
    if await role_for(telegram_id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return

    state["stage"] = "submitting"
    order_id = str(uuid.uuid4())
    quantity = int(state["quantity"])
    credits = await x_service_total_credits(telegram_id, "likes", quantity)
    try:
        reserved = await x_likes.reserve_order(
            telegram_id, order_id=order_id, post_url=str(state["url"]),
            quantity=quantity, credits=credits,
            message_chat_id=int(call.message.chat.id),
            message_id=int(call.message.message_id),
        )
    except x_likes.DuplicateActiveOrderError as exc:
        _pending_x_likes.pop(telegram_id, None)
        own_order = exc.owner_telegram_id == int(telegram_id)
        owner_text = (
            "Your existing X Likes order for this post is still Processing or has likes remaining."
            if own_order else
            "This post already has an X Likes order that is still Processing or has likes remaining."
        )
        await call.message.edit_text(
            "<code>𝕏 Likes Order Already Processing</code>\n\n"
            + owner_text + "\n\n"
            "Please wait until that order is completed before placing another X Likes order.\n\n"
            "Your credits were not deducted for this attempt.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        await call.answer("Existing X Likes order is still active.")
        return
    except Exception:
        logger.exception("[X_LIKES] Could not reserve credits for user %s", telegram_id)
        _pending_x_likes.pop(telegram_id, None)
        await call.answer("Could not place the order. Your credits were not changed.", show_alert=True)
        return
    if not reserved:
        _pending_x_likes.pop(telegram_id, None)
        await call.answer("Insufficient purchased credits. Please top up and try again.", show_alert=True)
        return

    _pending_x_likes.pop(telegram_id, None)
    await call.message.edit_text(
        "<code>Submitting your 𝕏 Likes order…</code>\n\n"
        f"<code>Quantity: {quantity:,}</code>\n<code>Credits reserved: {credits:,}</code>",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Submitting order…")
    try:
        response = await the_owlet_client.add_order(
            x_likes.LIKES_SERVICE_ID, str(state["url"]), quantity,
        )
        payload = response if isinstance(response, dict) else {"response": str(response)[:500]}
        provider_id = str(payload.get("order") or payload.get("order_id") or "").strip()
        if not provider_id:
            await x_likes.update_order(
                order_id, status="checking", provider_response=payload,
                failure_reason="Provider response did not include an order ID; manual reconciliation required.",
            )
            await _notify_likes_manual_review(call.bot, order_id, telegram_id, "Provider response did not include an order ID")
            await call.message.answer(
                "<b>Order received for verification.</b>\n\n"
                "The provider did not return an order ID. Your credits remain reserved while we verify the submission. "
                "Please do not submit the same order again. Support has been notified.",
                parse_mode=ParseMode.HTML,
            )
            return
        await x_likes.update_order(
            order_id, status="processing", provider_order_id=provider_id,
            provider_response=payload,
        )
        await _notify_super_admin_new_order(
            call.bot, username=call.from_user.username, service="𝕏 Likes",
            order_id=order_id, post_url=str(state["url"]), quantity=quantity,
            unit="likes", credits=credits,
        )
        submitted_body = (
            "<code>𝕏 Likes Order Submitted</code>\n\n"
            "Your order has been successfully submitted!\n\n"
            f"<code>Post:</code> <a href='{html.escape(str(state['url']), quote=True)}'>Open 𝕏 post</a>\n"
            f"<code>Order ID: {html.escape(order_id[:8].upper())}</code>\n\n"
            f"<code>Quantity: {quantity:,} likes</code>\n"
            f"<code>Credits used: 💳 {credits:,} credits</code>\n\n"
            "<code>Order Status: Processing</code>\n\n"
            "<code>You can place another order for same link when this Completed.</code>"
        )
        order_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xlikes:orders"),
        ]])
        try:
            await call.message.edit_text(
                submitted_body, parse_mode=ParseMode.HTML, reply_markup=order_keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("[LIKES] Could not edit original submitted-order message; sending fallback")
            try:
                await call.bot.send_message(
                    telegram_id, submitted_body, parse_mode=ParseMode.HTML,
                    reply_markup=order_keyboard, disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[LIKES] Could not send submitted-order fallback")
    except TheOwletError as exc:
        if exc.uncertain:
            await x_likes.update_order(
                order_id, status="checking",
                provider_response={"submission":"uncertain","message":str(exc)[:300]},
                failure_reason="Provider submission outcome is uncertain; manual reconciliation required.",
            )
            await _notify_likes_manual_review(call.bot, order_id, telegram_id, str(exc))
            await call.message.answer(
                "<b>Submission is being verified.</b>\n\n"
                "The provider connection ended before confirmation. Your credits remain reserved to prevent a duplicate charge. "
                "Please do not place this order again; support will verify its status.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await x_likes.update_order(
                order_id, status="failed",
                provider_response={"error":str(exc)[:300]}, failure_reason=str(exc)[:300],
            )
            refunded = await x_likes.refund_order(order_id, reason=str(exc))
            if refunded:
                state["stage"] = "maintenance"
                state["maintenance_message"] = "Likes service is temporarily under maintenance right now. Your credits and balance were unchanged."
                _pending_x_likes[telegram_id] = state
                try:
                    await call.message.edit_text(
                        "<code>Likes service is temporarily under maintenance right now. Your credits and balance were unchanged.</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="Check Again", callback_data="xlikes:confirm")
                        ]]),
                    )
                except Exception:
                    logger.exception("[LIKES] Could not restore maintenance message")
                await call.answer("Likes service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
                return
            if refunded:
                failure_body = (
                    "<code>𝕏 Likes Order Failed</code>\n\n"
                    "Unfortunately, your likes order could not be completed.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Quantity: {quantity:,} likes</code>\n"
                    f"<code>Order cost: 💳 {credits:,} credits</code>\n\n"
                    f"<code>💳 {credits:,} credits refunded</code>\n"
                    "Your credits have been returned to your balance."
                )
            else:
                failure_body = (
                    "<code>𝕏 Likes Refund Update</code>\n\n"
                    "Your order failed, but we couldn't automatically confirm the refund.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Refund amount: 💳 {credits:,} credits</code>\n\n"
                    "<code>Under review</code>\n"
                    "Our team has been notified. Your refund is being reviewed. Please contact support if needed."
                )
            failure_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Orders", callback_data="xlikes:orders"),
            ]])
            try:
                await call.message.edit_text(
                    failure_body, parse_mode=ParseMode.HTML, reply_markup=failure_keyboard,
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[LIKES] Could not edit original failed-order message; sending fallback")
                try:
                    await call.bot.send_message(
                        telegram_id, failure_body, parse_mode=ParseMode.HTML,
                        reply_markup=failure_keyboard, disable_web_page_preview=True,
                    )
                except Exception:
                    logger.exception("[LIKES] Could not send failed-order fallback")
            await x_likes.mark_failure_notified(order_id)
    except Exception:
        logger.exception("[X_LIKES] Unexpected submission error for order %s", order_id[:8])
        await x_likes.update_order(
            order_id, status="checking",
            provider_response={"submission":"unexpected_error"},
            failure_reason="Unexpected submission error; manual reconciliation required.",
        )
        await _notify_likes_manual_review(call.bot, order_id, telegram_id, "Unexpected provider submission error")
        await call.message.answer(
            "<b>Order status needs verification.</b>\n\n"
            "Your credits remain reserved. Please do not retry the same order while we check with the provider.",
            parse_mode=ParseMode.HTML,
        )

async def _render_x_service_orders(call: CallbackQuery, service: str, order_filter: str, *, page: int = 0):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return

    # Callbacks pass the full service namespace (xrepost/xlikes). Normalize
    # it once and reject unknown values so one service can never fall through
    # to the other service's order table.
    service_key = str(service or "").strip().lower()
    if service_key in {"repost", "xrepost"}:
        module = x_repost
        service_key = "xrepost"
        service_name = "𝕏 Repost"
        unit_name = "reposts"
        buy_again = "repost"
    elif service_key in {"bookmarks", "xbookmarks"}:
        module = x_bookmarks
        service_key = "xbookmarks"
        service_name = "𝕏 Bookmarks"
        unit_name = "bookmarks"
        buy_again = "bookmarks"
    elif service_key in {"likes", "xlikes"}:
        module = x_likes
        service_key = "xlikes"
        service_name = "𝕏 Likes"
        unit_name = "likes"
        buy_again = "likes"
    else:
        await call.answer("Unknown order service.", show_alert=True)
        return

    telegram_id = int(call.from_user.id)
    orders = await module.list_orders(telegram_id, limit=10000)
    completed_statuses = {"completed", "refunded"}
    matching = [
        order for order in orders
        if (str(order.get("status") or "unknown").strip().lower() in completed_statuses)
        == (order_filter == "completed")
    ]
    page_size = 5
    total_pages = max(1, (len(matching) + page_size - 1) // page_size)
    page = min(max(0, int(page)), total_pages - 1)
    page_items = matching[page * page_size:(page + 1) * page_size]
    heading = "Completed Orders" if order_filter == "completed" else "Processing Orders"
    lines = [f"<code>{service_name} {heading} · Page {page + 1}/{total_pages}</code>"]
    for order in page_items:
        status = str(order.get("status") or "unknown").replace("_", " ").title()
        lines.append(
            f"\n<code>Order ID: {html.escape(str(order['id'])[:8].upper())}</code>\n"
            f"<code>Quantity: {int(order['quantity']):,} {unit_name}</code>\n"
            f"<code>Credits: 💳 {int(order['credits']):,}</code>\n"
            f"<code>Status: {html.escape(status)}</code>"
        )
    if not page_items:
        lines.extend(["", "No completed orders yet." if order_filter == "completed" else "No orders in progress."])
    keyboard_rows = []
    if total_pages > 1:
        keyboard_rows.append([
            InlineKeyboardButton(style="primary",  text="← Prev", callback_data=f"{service_key}:orders:{order_filter}:{max(0, page - 1)}"),
            InlineKeyboardButton(style="primary",  text="Next →", callback_data=f"{service_key}:orders:{order_filter}:{min(total_pages - 1, page + 1)}"),
        ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="← Back to My Orders", callback_data=f"{service_key}:orders")
    ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="Buy Again", callback_data=f"xboost:{buy_again}"),
        InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
    ])
    await call.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows))
    await call.answer()


@router.callback_query(F.data == "xlikes:orders")
async def x_likes_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>Select the order you wanna check.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Processing Orders", callback_data="xlikes:orders:processing"),
                InlineKeyboardButton(style="success",  text="Completed Orders", callback_data="xlikes:orders:completed"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:likes")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "xrepost:orders")
async def x_repost_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>Select the order you wanna check.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Processing Orders", callback_data="xrepost:orders:processing"),
                InlineKeyboardButton(style="success",  text="Completed Orders", callback_data="xrepost:orders:completed"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:repost")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xlikes:orders:"))
async def x_likes_orders_filter(call: CallbackQuery):
    parts = call.data.split(":")
    order_filter = parts[2].lower() if len(parts) > 2 else ""
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except (TypeError, ValueError):
        page = 0
    if order_filter not in {"processing", "completed"}:
        await call.answer("Unknown order category.", show_alert=True)
        return
    await _render_x_service_orders(call, "xlikes", order_filter, page=page)


@router.callback_query(F.data.startswith("xrepost:orders:"))
async def x_repost_orders_filter(call: CallbackQuery):
    parts = call.data.split(":")
    order_filter = parts[2].lower() if len(parts) > 2 else ""
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except (TypeError, ValueError):
        page = 0
    if order_filter not in {"processing", "completed"}:
        await call.answer("Unknown order category.", show_alert=True)
        return
    await _render_x_service_orders(call, "xrepost", order_filter, page=page)


async def _x_likes_capture_input(message: Message) -> bool:
    if not message.from_user or not message.text:
        return False
    telegram_id = int(message.from_user.id)
    state = _pending_x_likes.get(telegram_id)
    if not state:
        return False
    raw = message.text.strip()
    chat_id, message_id = int(state["chat_id"]), int(state["message_id"])

    async def edit(body: str, markup=None):
        await message.bot.edit_message_text(
            body, chat_id=chat_id, message_id=message_id,
            parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )

    if raw.lower() in {"/cancel", "cancel"}:
        _pending_x_likes.pop(telegram_id, None)
        await edit("<b>𝕏 Likes checkout cancelled.</b>", _x_likes_keyboard())
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "quantity":
        if not raw.isdigit() or not x_likes.LIKES_MIN <= int(raw) <= x_likes.LIKES_MAX:
            await edit(
                "<b>Invalid quantity.</b>\n\nEnter a whole number from 15 to 1,500.",
                _x_likes_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        quantity = int(raw)
        state.update({"quantity":quantity,"credits":await x_service_total_credits(telegram_id, "likes", quantity),"stage":"link"})
        await edit(
            f"<b>{quantity:,} 𝕏 Likes</b>\n\nCost: <b>💳 {int(state['credits']):,} credits</b>\n\n"
            "Send the public 𝕏 post link you want to receive likes.",
            _x_likes_cancel_keyboard(),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "link":
        match = re.match(
            r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
            raw, re.IGNORECASE,
        )
        if not match:
            await edit(
                "<b>Invalid 𝕏 post link.</b>\n\nSend a public link in the format https://x.com/username/status/123456.",
                _x_likes_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["url"] = f"https://x.com/{match.group(1)}/status/{match.group(2)}"
        state["stage"] = "confirm"
        await edit(
            "<code>Confirm 𝕏 Likes Order</code>\n\n"
            f"<code>Quantity: {int(state['quantity']):,} likes</code>\n"
            f"<code>Cost: 💳 {int(state['credits']):,} credits</code>\n"
            f"<code>Target:</code> <a href=\"{html.escape(state['url'], quote=True)}\">Open 𝕏 post</a>\n\n"
            "Confirm to reserve credits and submit your order.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Confirm", callback_data="xlikes:confirm"),
                InlineKeyboardButton(style="success",  text="Cancel", callback_data="xlikes:cancel"),
            ]]),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True
    return False




@router.callback_query(F.data == "xboost:premium")
async def x_boost_premium(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<code>𝕏 Premium Subscription\n\n"
        "Get your X Premium subscription for just $5.\n"
        "To get yours, contact @Oaaketh.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success", text="← X Boost", callback_data="xboost:open"),
            InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
        ]]),
        disable_web_page_preview=True,
    )
    await call.answer()


def _x_repost_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="50", callback_data="xrepost:quantity:50"),
            InlineKeyboardButton(style="success",  text="100", callback_data="xrepost:quantity:100"),
        ],
        [
            InlineKeyboardButton(style="success",  text="200", callback_data="xrepost:quantity:200"),
            InlineKeyboardButton(style="success",  text="500", callback_data="xrepost:quantity:500"),
        ],
        [InlineKeyboardButton(style="success",  text="Custom", callback_data="xrepost:custom")],
        [
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xrepost:orders"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
        ],
    ])


def _x_repost_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="xrepost:cancel")
    ]])


@router.callback_query(F.data == "xboost:repost")
async def x_repost_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts.pop(int(call.from_user.id), None)
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    _pending_x_likes.pop(int(call.from_user.id), None)
    repost_rate = await x_service_credits_per_unit(int(call.from_user.id), "reposts")
    await call.message.edit_text(
        "<code>𝕏 Repost</code>\n\nChoose how many reposts you want.\n"
        f"<code>Price: 💳 {repost_rate} credits per repost · Minimum: 50 · Maximum: 2,000</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_repost_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xrepost:quantity:"))
async def x_repost_quantity(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    try:
        quantity = int(call.data.rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        await call.answer("Invalid quantity.", show_alert=True)
        return
    if not x_repost.REPOST_MIN <= quantity <= x_repost.REPOST_MAX:
        await call.answer("Choose between 50 and 2,000 reposts.", show_alert=True)
        return
    _pending_x_reposts[int(call.from_user.id)] = {
        "stage": "link", "quantity": quantity,
        "credits": quantity * await x_service_credits_per_unit(int(call.from_user.id), "reposts"),
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        f"<code>{quantity:,} 𝕏 Reposts</code>\n\n"
        f"<code>Cost: 💳 {int(_pending_x_reposts[int(call.from_user.id)]['credits']):,} credits</code>\n\n"
        "Send the public 𝕏 post link you want to receive reposts.",
        parse_mode=ParseMode.HTML, reply_markup=_x_repost_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xrepost:custom")
async def x_repost_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts[int(call.from_user.id)] = {
        "stage": "quantity", "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await call.message.edit_text(
        "<code>Custom 𝕏 Reposts</code>\n\nEnter a whole-number quantity.\n"
        "<code>Minimum: 50 · Maximum: 2,000</code>\n"
        f"<code>Price: {await x_service_credits_per_unit(int(call.from_user.id), 'reposts')} credits per repost</code>.",
        parse_mode=ParseMode.HTML, reply_markup=_x_repost_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xrepost:cancel")
async def x_repost_cancel(call: CallbackQuery):
    _pending_x_reposts.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<b>𝕏 Repost checkout cancelled.</b>",
        parse_mode=ParseMode.HTML, reply_markup=_x_repost_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xrepost:confirm")
async def x_repost_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_reposts.get(telegram_id) or {}
    if state.get("stage") == "maintenance":
        await call.answer(state.get("maintenance_message") or "Repost service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
        return
    if state.get("stage") != "confirm":
        await call.answer("Please start a new repost order.", show_alert=True)
        return
    if await role_for(telegram_id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return

    quantity = int(state["quantity"])
    credits = quantity * await x_service_credits_per_unit(telegram_id, "reposts")
    order_id = str(uuid.uuid4())
    state["stage"] = "submitting"
    try:
        reserved = await x_repost.reserve_order(
            telegram_id, order_id=order_id, post_url=str(state["url"]),
            quantity=quantity, credits=credits,
            message_chat_id=int(call.message.chat.id),
            message_id=int(call.message.message_id),
        )
    except x_repost.DuplicateActiveOrderError as exc:
        _pending_x_reposts.pop(telegram_id, None)
        own_order = exc.owner_telegram_id == int(telegram_id)
        owner_text = (
            "Your existing X Repost order for this post is still Processing or has reposts remaining."
            if own_order else
            "This post already has an X Repost order that is still Processing or has reposts remaining."
        )
        await call.message.edit_text(
            "<code>𝕏 Repost Order Already Processing</code>\n\n"
            + owner_text + "\n\n"
            "Please wait until that order is completed before placing another X Repost order.\n\n"
            "Your credits were not deducted for this attempt.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        await call.answer("Existing X Repost order is still active.")
        return
    except Exception:
        logger.exception("[X_REPOST] Could not reserve credits for user %s", telegram_id)
        _pending_x_reposts.pop(telegram_id, None)
        await call.answer("Could not place the order. Your credits were not changed.", show_alert=True)
        return
    if not reserved:
        _pending_x_reposts.pop(telegram_id, None)
        await call.answer("Insufficient purchased credits. Please top up and try again.", show_alert=True)
        return

    _pending_x_reposts.pop(telegram_id, None)
    await call.message.edit_text(
        "<code>Submitting your 𝕏 Repost order…</code>\n\n"
        f"<code>Quantity: {quantity:,}</code>\n<code>Credits reserved: {credits:,}</code>",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Submitting order…")
    try:
        response = await rss_client.add_order(
            x_repost.REPOST_SERVICE_ID, str(state["url"]), quantity,
        )
        payload = response if isinstance(response, dict) else {"response": str(response)[:500]}
        provider_id = str(payload.get("order") or payload.get("order_id") or "").strip()
        if not provider_id:
            await x_repost.update_order(
                order_id, status="checking", provider_response=payload,
                failure_reason="RSS did not return an order ID; manual reconciliation required.",
            )
            for admin_id in get_settings().super_admin_ids:
                try:
                    await call.bot.send_message(
                        int(admin_id),
                        "<b>𝕏 Repost order needs manual provider verification</b>\n\n"
                        f"Order: <code>{order_id[:8].upper()}</code>\n"
                        f"Customer ID: <code>{telegram_id}</code>\n"
                        "RSS did not return an order ID. Credits remain reserved; do not submit a replacement.",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    logger.exception("[X_REPOST] Could not alert Super Admin %s", admin_id)
            await call.message.answer(
                "<b>Order received for verification.</b>\n\n"
                "The provider did not return an order ID. Your credits remain reserved while we verify the submission. "
                "Please do not submit the same order again. Support has been notified.",
                parse_mode=ParseMode.HTML,
            )
            return
        await x_repost.update_order(
            order_id, status="processing", provider_order_id=provider_id,
            provider_response=payload,
        )
        await _notify_super_admin_new_order(
            call.bot, username=call.from_user.username, service="𝕏 Repost",
            order_id=order_id, post_url=str(state["url"]), quantity=quantity,
            unit="reposts", credits=credits,
        )
        submitted_body = (
            "<code>𝕏 Repost Order Submitted</code>\n\n"
            "Your order has been successfully submitted!\n\n"
            f"<code>Post:</code> <a href='{html.escape(str(state['url']), quote=True)}'>Open 𝕏 post</a>\n"
            f"<code>Order ID: {html.escape(order_id[:8].upper())}</code>\n\n"
            f"<code>Quantity: {quantity:,} reposts</code>\n"
            f"<code>Credits used: 💳 {credits:,} credits</code>\n\n"
            "<code>Order Status: Processing</code>\n\n"
            "<code>You can place another order for same link when this Completed.</code>"
        )
        order_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xrepost:orders"),
        ]])
        try:
            await call.message.edit_text(
                submitted_body, parse_mode=ParseMode.HTML, reply_markup=order_keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("[REPOST] Could not edit original submitted-order message; sending fallback")
            try:
                await call.bot.send_message(
                    telegram_id, submitted_body, parse_mode=ParseMode.HTML,
                    reply_markup=order_keyboard, disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[REPOST] Could not send submitted-order fallback")
    except RssError as exc:
        if exc.uncertain:
            await x_repost.update_order(
                order_id, status="checking",
                provider_response={"submission":"uncertain","message":str(exc)[:300]},
                failure_reason="RSS submission outcome is uncertain; manual reconciliation required.",
            )
            for admin_id in get_settings().super_admin_ids:
                try:
                    await call.bot.send_message(
                        int(admin_id),
                        "<b>𝕏 Repost submission needs verification</b>\n\n"
                        f"Order: <code>{order_id[:8].upper()}</code>\nCustomer ID: <code>{telegram_id}</code>\n"
                        f"Reason: {html.escape(str(exc)[:400])}\n\nCredits remain reserved to prevent a duplicate order.",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    logger.exception("[X_REPOST] Could not alert Super Admin %s", admin_id)
            await call.message.answer(
                "<b>Submission is being verified.</b>\n\n"
                "The provider connection ended before confirmation. Your credits remain reserved to prevent a duplicate charge. "
                "Please do not place this order again; support will verify its status.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await x_repost.update_order(
                order_id, status="failed",
                provider_response={"error":str(exc)[:300]}, failure_reason=str(exc)[:300],
            )
            refunded = await x_repost.refund_order(order_id, reason=str(exc))
            if refunded:
                state["stage"] = "maintenance"
                state["maintenance_message"] = "Repost service is temporarily under maintenance right now. Your credits and balance were unchanged."
                _pending_x_reposts[telegram_id] = state
                try:
                    await call.message.edit_text(
                        "<code>Repost service is temporarily under maintenance right now. Your credits and balance were unchanged.</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="Check Again", callback_data="xrepost:confirm")
                        ]]),
                    )
                except Exception:
                    logger.exception("[REPOST] Could not restore maintenance message")
                await call.answer("Repost service is temporarily under maintenance right now. Your credits and balance were unchanged.", show_alert=True)
                return
            if refunded:
                failure_body = (
                    "<code>𝕏 Repost Order Failed</code>\n\n"
                    "Unfortunately, your repost order could not be completed.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Quantity: {quantity:,} reposts</code>\n"
                    f"<code>Order cost: 💳 {credits:,} credits</code>\n\n"
                    f"<code>💳 {credits:,} credits refunded</code>\n"
                    "Your credits have been returned to your balance."
                )
            else:
                failure_body = (
                    "<code>𝕏 Repost Refund Update</code>\n\n"
                    "Your order failed, but we couldn't automatically confirm the refund.\n\n"
                    f"<code>Order ID: {order_id[:8].upper()}</code>\n"
                    f"<code>Refund amount: 💳 {credits:,} credits</code>\n\n"
                    "<code>Under review</code>\n"
                    "Our team has been notified. Your refund is being reviewed. Please contact support if needed."
                )
            failure_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Orders", callback_data="xrepost:orders"),
            ]])
            try:
                await call.message.edit_text(
                    failure_body, parse_mode=ParseMode.HTML, reply_markup=failure_keyboard,
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.exception("[REPOST] Could not edit original failed-order message; sending fallback")
                try:
                    await call.bot.send_message(
                        telegram_id, failure_body, parse_mode=ParseMode.HTML,
                        reply_markup=failure_keyboard, disable_web_page_preview=True,
                    )
                except Exception:
                    logger.exception("[REPOST] Could not send failed-order fallback")
            await x_repost.mark_failure_notified(order_id)
    except Exception:
        logger.exception("[X_REPOST] Unexpected submission error for order %s", order_id[:8])
        await x_repost.update_order(
            order_id, status="checking",
            provider_response={"submission":"unexpected_error"},
            failure_reason="Unexpected submission error; manual reconciliation required.",
        )
        for admin_id in get_settings().super_admin_ids:
            try:
                await call.bot.send_message(
                    int(admin_id),
                    "<b>𝕏 Repost order needs manual verification</b>\n\n"
                    f"Order: <code>{order_id[:8].upper()}</code>\nCustomer ID: <code>{telegram_id}</code>\n"
                    "An unexpected error occurred. Credits remain reserved; do not submit a replacement.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.exception("[X_REPOST] Could not alert Super Admin %s", admin_id)
        await call.message.answer(
            "<b>Order status needs verification.</b>\n\n"
            "Your credits remain reserved. Please do not retry the same order while we check with the provider.",
            parse_mode=ParseMode.HTML,
        )





async def _x_repost_capture_input(message: Message) -> bool:
    if not message.from_user or not message.text:
        return False
    telegram_id = int(message.from_user.id)
    state = _pending_x_reposts.get(telegram_id)
    if not state:
        return False
    raw = message.text.strip()
    chat_id, message_id = int(state["chat_id"]), int(state["message_id"])

    async def edit(body: str, markup=None):
        await message.bot.edit_message_text(
            body, chat_id=chat_id, message_id=message_id,
            parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )

    if raw.lower() in {"/cancel", "cancel"}:
        _pending_x_reposts.pop(telegram_id, None)
        await edit("<b>𝕏 Repost checkout cancelled.</b>", _x_repost_keyboard())
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "quantity":
        if not raw.isdigit() or not x_repost.REPOST_MIN <= int(raw) <= x_repost.REPOST_MAX:
            await edit(
                "<b>Invalid quantity.</b>\n\nEnter a whole number from 50 to 2,000.",
                _x_repost_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        quantity = int(raw)
        repost_rate = await x_service_credits_per_unit(telegram_id, "reposts")
        state.update({
            "quantity": quantity,
            "credits": quantity * repost_rate,
            "stage": "link",
        })
        await edit(
            f"<b>{quantity:,} 𝕏 Reposts</b>\n\n"
            f"Cost: <b>💳 {int(state['credits']):,} credits</b>\n\n"
            "Send the public 𝕏 post link you want to receive reposts.",
            _x_repost_cancel_keyboard(),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True

    if state.get("stage") == "link":
        match = re.match(
            r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
            raw, re.IGNORECASE,
        )
        if not match:
            await edit(
                "<b>Invalid 𝕏 post link.</b>\n\nSend a public link in the format https://x.com/username/status/123456.",
                _x_repost_cancel_keyboard(),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return True
        state["url"] = f"https://x.com/{match.group(1)}/status/{match.group(2)}"
        state["stage"] = "confirm"
        await edit(
            "<code>Confirm 𝕏 Repost Order</code>\n\n"
            f"<code>Quantity: {int(state['quantity']):,} reposts</code>\n"
            f"<code>Cost: 💳 {int(state['credits']):,} credits</code>\n"
            f"<code>Target:</code> <a href=\"{html.escape(state['url'], quote=True)}\">Open 𝕏 post</a>\n\n"
            "Confirm to reserve credits and submit your order.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Confirm", callback_data="xrepost:confirm"),
                InlineKeyboardButton(style="success",  text="Cancel", callback_data="xrepost:cancel"),
            ]]),
        )
        try:
            await message.delete()
        except Exception:
            pass
        return True
    return False


@router.callback_query(F.data == "xviews:open")
async def x_views_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_reposts.pop(int(call.from_user.id), None)
    _pending_x_bookmarks.pop(int(call.from_user.id), None)
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    _pending_x_likes.pop(int(call.from_user.id), None)
    await call.message.edit_text(
        "<code>Choose your delivery needs</code>\n\n<code>Select how you want your X Views delivered.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Quick Drip", callback_data="xviews:delivery:quick"),
                InlineKeyboardButton(style="success",  text="Slow Drip", callback_data="xviews:delivery:slow"),
            ],
            [
                InlineKeyboardButton(style="success",  text="My Orders", callback_data="xviews:orders"),
                InlineKeyboardButton(style="success",  text="← Back", callback_data="xboost:open"),
            ],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xviews:delivery:"))
async def x_views_choose_delivery(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    delivery = call.data.rsplit(":", 1)[-1]
    if delivery not in {"quick", "slow"}:
        await call.answer("That delivery option is unavailable.", show_alert=True)
        return
    rate = await x_views_credits_per_1000(int(call.from_user.id), delivery)
    if delivery == "slow":
        _pending_x_views[int(call.from_user.id)] = {
            "stage": "duration", "delivery": delivery, "rate": rate,
            "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
        }
        await _save_durable_x_views_state(int(call.from_user.id), _pending_x_views[int(call.from_user.id)])
        await call.message.edit_text(
            f"<b>Slow Drip · {rate} credits per 1,000 views</b>\n\n"
            "Choose how long you want your views delivered.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="6 Hours", callback_data="xviews:duration:6"),
                    InlineKeyboardButton(style="success",  text="18 Hours", callback_data="xviews:duration:18"),
                ],
                [
                    InlineKeyboardButton(style="success",  text="48 Hours", callback_data="xviews:duration:48"),
                    InlineKeyboardButton(style="success",  text="Custom", callback_data="xviews:duration:custom"),
                ],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="xviews:cancel")],
            ]),
        )
    else:
        _pending_x_views[int(call.from_user.id)] = {
            "delivery": delivery, "rate": rate,
            "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
        }
        await _save_durable_x_views_state(int(call.from_user.id), _pending_x_views[int(call.from_user.id)])
        await call.message.edit_text(
            f"<code>Quick Drip · {rate} Credits per 1,000 views · Choose a package.</code>",
            parse_mode=ParseMode.HTML, reply_markup=_x_views_package_keyboard(delivery, rate),
        )
    await call.answer()


@router.callback_query(F.data.startswith("xviews:duration:"))
async def x_views_choose_duration(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    value = call.data.rsplit(":", 1)[-1]
    state = _pending_x_views.get(int(call.from_user.id)) or {}
    if state.get("delivery") != "slow":
        await call.answer("Please choose Slow Drip first.", show_alert=True)
        return
    if value == "custom":
        state["stage"] = "duration"
        _pending_x_views[int(call.from_user.id)] = state
        await _save_durable_x_views_state(int(call.from_user.id), state)
        await call.message.edit_text(
            "<b>Slow Drip · Custom Duration</b>\n\n"
            "Send the duration you want, such as <code>5 hours</code>, <code>3 days</code>, or <code>12 hours</code>.\n"
            "Minimum: 2 hours · Maximum: 30 days",
            parse_mode=ParseMode.HTML,
            reply_markup=_x_views_cancel_keyboard(),
        )
        await call.answer()
        return
    try:
        hours = int(value)
    except ValueError:
        await call.answer("Invalid duration.", show_alert=True)
        return
    if hours not in {6, 18, 48}:
        await call.answer("Invalid duration.", show_alert=True)
        return
    state["duration_seconds"] = hours * 3600
    state["stage"] = "choose_package"
    _pending_x_views[int(call.from_user.id)] = state
    await _save_durable_x_views_state(int(call.from_user.id), state)
    await call.message.edit_text(
        f"<b>Slow Drip · {hours} Hours</b>\n\nPrice: {int(state.get('rate') or 10)} credits per 1,000 views. Choose a views package or Custom quantity.",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_views_package_keyboard("slow", int(state.get("rate") or 10)),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xviews:package:"))
async def x_views_choose_package(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    parts = call.data.split(":")
    delivery = parts[-2] if len(parts) == 4 else "slow"
    try:
        quantity = int(parts[-1])
        previous_state = _pending_x_views.get(int(call.from_user.id)) or {}
        rate = int(previous_state.get("rate") or await x_views_credits_per_1000(int(call.from_user.id), delivery))
        if quantity not in {1000, 5000, 10000, 20000}:
            raise ValueError
        cost = quantity * rate // 1000
    except (ValueError, KeyError):
        await call.answer("That package is unavailable.", show_alert=True)
        return
    previous_state = _pending_x_views.get(int(call.from_user.id)) or {}
    _pending_x_views[int(call.from_user.id)] = {
        "stage": "link", "quantity": quantity, "credits": cost,
        "delivery": delivery, "rate": rate,
        "duration_seconds": int(previous_state.get("duration_seconds") or 0),
        "chat_id": int(call.message.chat.id), "message_id": int(call.message.message_id),
    }
    await _save_durable_x_views_state(int(call.from_user.id), _pending_x_views[int(call.from_user.id)])
    await call.message.edit_text(
        f"<b>{quantity:,} X Views</b>\n\nCost: <b>💳 {cost:,} credits</b>\n\n"
        "Send the X post link you want to promote.",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_views_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xviews:custom"))
async def x_views_custom(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    parts = call.data.split(":")
    delivery = parts[2] if len(parts) == 3 else "slow"
    if delivery not in {"quick", "slow"}:
        await call.answer("That delivery option is unavailable.", show_alert=True)
        return
    previous_state = _pending_x_views.get(int(call.from_user.id)) or {}
    rate = await x_views_credits_per_1000(int(call.from_user.id), delivery)
    _pending_x_views[int(call.from_user.id)] = {
        "stage": "quantity", "delivery": delivery, "rate": rate,
        "duration_seconds": int(previous_state.get("duration_seconds") or 0),
        "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await _save_durable_x_views_state(int(call.from_user.id), _pending_x_views[int(call.from_user.id)])
    await call.message.edit_text(
        "<b>Custom X Views</b>\n\nEnter your quantity.\n"
        "Minimum: 100 · Maximum: 20,000,000\n"
        "Any whole-number quantity is accepted.\n\n"
        f"Pricing: {int(_pending_x_views[int(call.from_user.id)].get('rate') or 15)} credits per 1,000 views.",
        parse_mode=ParseMode.HTML,
        reply_markup=_x_views_cancel_keyboard(),
    )
    await call.answer()


@router.callback_query(F.data == "xviews:orders")
async def x_views_orders(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    await call.message.edit_text(
        "<code>Select the order you wanna check.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Processing Orders", callback_data="xviews:orders:processing"),
                InlineKeyboardButton(style="success",  text="Completed Order", callback_data="xviews:orders:completed"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="xviews:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("xviews:orders:"))
async def x_views_orders_filter(call: CallbackQuery):
    parts = call.data.split(":")
    order_filter = parts[2].strip().lower() if len(parts) > 2 else ""
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except (TypeError, ValueError):
        page = 0
    if order_filter not in {"processing", "completed"}:
        await call.answer("Unknown order category.", show_alert=True)
        return
    await _render_x_views_orders(call, order_filter, page=page)


async def _x_views_order_progress(item: dict, *, refresh_provider: bool = False) -> dict:
    quantity = max(0, int(item.get("quantity") or 0))
    current_status = str(item.get("status") or "unknown").strip().lower()
    provider_order_id = item.get("provider_order_id")
    provider = item.get("provider")
    provider_data = item.get("provider_response") or {}
    if isinstance(provider_data, str):
        try:
            provider_data = json.loads(provider_data)
        except (TypeError, ValueError):
            provider_data = {}
    if not isinstance(provider_data, dict):
        provider_data = {}
    delivery_type = str(item.get("delivery_type") or "quick").lower()
    delivery_state = item.get("delivery_state") or {}
    if isinstance(delivery_state, str):
        try:
            delivery_state = json.loads(delivery_state)
        except (TypeError, ValueError):
            delivery_state = {}
    if not isinstance(delivery_state, dict):
        delivery_state = {}

    if (
        refresh_provider and delivery_type != "slow"
        and current_status in {"processing", "pending", "in_progress", "partial"}
        and provider_order_id
    ):
        try:
            fresh_data = (
                await rss_client.order_status(str(provider_order_id))
                if provider == "rss"
                else await owlet_client.order_status(str(provider_order_id))
            )
            if isinstance(fresh_data, dict):
                provider_data = fresh_data
                raw_status = str(fresh_data.get("status") or current_status)
                normalized = raw_status.strip().lower().replace(" ", "_").replace("-", "_")
                if normalized == "canceled":
                    normalized = "cancelled"
                if normalized in {"completed", "partial", "processing", "pending", "cancelled", "failed", "in_progress"}:
                    current_status = normalized
                    await repository.update_x_views_order(
                        str(item["id"]), status=current_status,
                        provider_response=fresh_data,
                    )
        except (RssError, OwletError):
            pass

    provider_status = str(provider_data.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_")
    is_cancelled = (
        current_status in {"cancelled", "canceled"}
        or (current_status == "refunded" and provider_status in {"cancelled", "canceled"})
    )
    remains_raw = provider_data.get("remains", provider_data.get("remaining", provider_data.get("remaining_views")))
    try:
        remaining = max(0, min(quantity, int(float(remains_raw)))) if remains_raw is not None else (
            0 if current_status == "completed" else quantity
        )
    except (TypeError, ValueError, OverflowError):
        remaining = 0 if current_status == "completed" else quantity
    if delivery_type == "slow" and delivery_state:
        delivered = max(0, min(quantity, int(delivery_state.get("completed_views") or 0)))
        remaining = max(0, quantity - delivered)
        if not is_cancelled:
            current_status = "completed" if remaining == 0 and delivered >= quantity else "processing"
    else:
        delivered = max(0, quantity - remaining)
    is_completed = is_cancelled or (remaining == 0 and delivered >= quantity)
    return {
        "quantity": quantity,
        "credits": int(item.get("credits") or 0),
        "delivered": delivered,
        "remaining": remaining,
        "is_cancelled": is_cancelled,
        "is_completed": is_completed,
        "display_status": "Cancelled" if is_cancelled else ("Completed" if is_completed else "Processing"),
    }


async def _render_x_views_orders(call: CallbackQuery, order_filter: str, *, page: int = 0):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))

    # Classify the complete history before slicing so each status has its own
    # independent 5-order pages and older orders never disappear.
    orders = await repository.list_x_views_orders(int(call.from_user.id), limit=10000)
    matching = []
    for item in orders:
        progress = await _x_views_order_progress(item)
        if (order_filter == "completed" and progress["is_completed"]) or (
            order_filter == "processing" and not progress["is_completed"]
        ):
            matching.append((item, progress))

    page_size = 5
    total_pages = max(1, (len(matching) + page_size - 1) // page_size)
    page = min(max(0, int(page)), total_pages - 1)
    page_items = matching[page * page_size:(page + 1) * page_size]
    heading = "Completed Orders" if order_filter == "completed" else "Processing Orders"
    lines = [f"<code>{heading} · Page {page + 1}/{total_pages}</code>"]
    valid_tweet_links = []

    for item, _ in page_items:
        # Refresh only the ten visible Quick Drip orders, not the user's entire
        # history, to avoid unnecessary provider API calls during pagination.
        progress = await _x_views_order_progress(item, refresh_provider=True)
        short_id = str(item["id"])[:8].upper()
        order_lines = [
            f"\n<code>Order ID: {short_id}</code>",
            f"\n<code>Quantity: {progress['quantity']:,} views</code>",
            f"\n<code>Credits: 💳 {progress['credits']:,}</code>",
            f"\n<code>Status: {progress['display_status']}</code>",
            f"\n<code>Delivered: {progress['delivered']:,}</code>",
        ]
        if order_filter == "processing":
            order_lines.append(f"\n<code>Remaining: {progress['remaining']:,}</code>")
        lines.append("".join(order_lines))
        post_url = str(item.get("post_url") or "").strip()
        if post_url.startswith(("https://x.com/", "https://twitter.com/")):
            valid_tweet_links.append(post_url)

    if not page_items:
        lines.extend(["", "No completed orders yet." if order_filter == "completed" else "No orders in progress."])

    keyboard_rows = []
    if valid_tweet_links:
        keyboard_rows.append([
            InlineKeyboardButton(style="success",  text="View Tweet", callback_data="xviews:tweets")
        ])
    if total_pages > 1:
        keyboard_rows.append([
            InlineKeyboardButton(style="primary",  text="← Prev",
                callback_data=f"xviews:orders:{order_filter}:{max(0, page - 1)}",
            ),
            InlineKeyboardButton(style="primary",  text="Next →",
                callback_data=f"xviews:orders:{order_filter}:{min(total_pages - 1, page + 1)}",
            ),
        ])
    keyboard_rows.append([
        InlineKeyboardButton(style="success",  text="← Back to My Orders", callback_data="xviews:orders")
    ])
    await call.message.edit_text(
        "\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
    )
    await call.answer()



@router.callback_query(F.data == "xviews:tweets")
async def x_views_open_tweets(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    orders = await repository.list_x_views_orders(int(call.from_user.id), limit=10)
    links = []
    for item in orders:
        post_url = str(item.get("post_url") or "").strip()
        if post_url.startswith(("https://x.com/", "https://twitter.com/")) and post_url not in links:
            links.append(post_url)
    if not links:
        await call.answer("No tweet links are available in your orders.", show_alert=True)
        return
    link_lines = [
        f'<a href="{html.escape(url, quote=True)}">Open Tweet on X</a>'
        for url in links
    ]
    body = "<b>Tweets from My Orders</b>\n\n" + "\n".join(link_lines)
    await call.message.edit_text(
        body,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="← Back to My Orders", callback_data="xviews:orders")
        ]]),
    )
    await call.answer()
@router.callback_query(F.data == "xviews:cancel")
async def x_views_cancel(call: CallbackQuery):
    _pending_x_views.pop(int(call.from_user.id), None)
    await _delete_durable_x_views_state(int(call.from_user.id))
    await _delete_durable_x_views_state(int(call.from_user.id))
    await call.message.edit_text(
        "<b>X Views checkout cancelled.</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Buy 𝕏 Views", callback_data="xviews:open")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "xviews:confirm")
async def x_views_confirm(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    state = _pending_x_views.get(telegram_id)
    if not state or state.get("stage") != "confirm":
        await call.answer("This checkout has expired. Start again.", show_alert=True)
        return

    # Lock the UI against double taps while the provider request is running.
    state["stage"] = "submitting"
    order_id = str(uuid.uuid4())
    state["order_id"] = order_id
    await _save_durable_x_views_state(telegram_id, state)
    quantity = int(state["quantity"])
    credits = int(state["credits"])
    post_url = str(state["url"])
    delivery = str(state.get("delivery") or "quick")
    duration_seconds = int(state.get("duration_seconds") or 0)
    batch_plan = _slow_drip_batch_plan(quantity, duration_seconds) if delivery == "slow" else [quantity]

    try:
        order = await repository.create_x_views_order(
            telegram_id, order_id=order_id, post_url=post_url,
            quantity=quantity, credits=credits,
            delivery_type=str(state.get("delivery") or "quick"),
            delivery_duration_seconds=int(state.get("duration_seconds") or 0) or None,
            batch_plan=batch_plan if delivery == "slow" else None,
        )
    except repository.DuplicateActiveOrderError as exc:
        _pending_x_views.pop(telegram_id, None)
        await _delete_durable_x_views_state(telegram_id)
        own_order = exc.owner_telegram_id == int(telegram_id)
        owner_text = (
            "Your existing X Views order for this post is still Processing or has views remaining."
            if own_order else
            "This post already has an X Views order that is still Processing or has views remaining."
        )
        await call.message.edit_text(
            "<code>𝕏 Views Order Already Processing</code>\n\n"
            + owner_text + "\n\n"
            "Please wait until that order is completed before placing another X Views order.\n\n"
            "Your credits were not deducted for this attempt.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        await call.answer("Existing X Views order is still active.")
        return
    except Exception:
        logger.exception("[X_VIEWS] Could not reserve credits or create order")
        state["stage"] = "confirm"
        state.pop("order_id", None)
        await _save_durable_x_views_state(telegram_id, state)
        await call.answer("Could not start the order. Please try again.", show_alert=True)
        return

    if not order:
        # No eligible X Views balance: close this checkout silently and reuse
        # the same Telegram message for the existing credit-purchase flow.
        _pending_x_views.pop(telegram_id, None)
        await _delete_durable_x_views_state(telegram_id)
        await call.answer(
            "Insufficient Credits!\n\nYou need credits to purchase X Views. Purchase credits to continue.",
            show_alert=True,
        )
        await call.message.edit_text(
            "<code>How many credits would you like to buy?</code>\n\n"
            "<code>Choose a suggested amount or select Custom.</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="100", callback_data="credits:package:100"),
                    InlineKeyboardButton(style="success",  text="500", callback_data="credits:package:500"),
                ],
                [
                    InlineKeyboardButton(style="success",  text="1,000", callback_data="credits:package:1000"),
                    InlineKeyboardButton(style="success",  text="Custom", callback_data="credits:custom"),
                ],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:purchase_cancel")],
            ]),
        )
        return

    await call.message.edit_text(
        "<code>Submitting your X Views order…</code>\n\n"
        f"<code>Quantity: {quantity:,} views</code>\n"
        f"<code>Cost: 💳 {credits:,} credits</code>\n"
        "Please wait while Noyra processes your order.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Order processing")

    # Delivery choice selects the provider; provider identity stays internal.
    provider_quantity = int(batch_plan[0])
    # Quick Drip: RSS is primary; Owlet is the fallback. Slow Drip keeps
    # its existing RSS-first routing below.
    provider_name = "rss"
    provider_order_id = None
    provider_response = None
    uncertain = False
    if delivery == "quick":
        try:
            result = await rss_client.add_order(6451, post_url, provider_quantity)
            provider_response = result if isinstance(result, dict) else {"response": str(result)[:500]}
            provider_order_id = str(result.get("order") or result.get("order_id") or "") if isinstance(result, dict) else ""
            if not provider_order_id:
                uncertain = True
        except RssError as exc:
            if exc.uncertain:
                # RSS may have accepted the order despite a lost response.
                # Do not submit to Owlet as that could duplicate the views.
                uncertain = True
                provider_response = {"message": str(exc)[:300], "uncertain": True}
            else:
                provider_name = "owlet"
                provider_response = {"rss_rejected": str(exc)[:250], "fallback_provider": "owlet"}
                logger.warning("[X_VIEWS] RSS rejected Quick Drip clearly; retrying through Owlet")
                try:
                    result = await owlet_client.add_order(22178, post_url, provider_quantity)
                    provider_response["owlet_response"] = result if isinstance(result, dict) else {"response": str(result)[:500]}
                    provider_order_id = str(result.get("order") or result.get("order_id") or "") if isinstance(result, dict) else ""
                    if not provider_order_id:
                        uncertain = True
                except OwletError as owlet_exc:
                    uncertain = bool(owlet_exc.uncertain)
                    provider_response["owlet_error"] = str(owlet_exc)[:300]
                    provider_response["uncertain"] = uncertain
    else:
        try:
            result = await rss_client.add_order(6451, post_url, provider_quantity)
            provider_response = result if isinstance(result, dict) else {"response": str(result)[:500]}
            provider_order_id = str(result.get("order") or result.get("order_id") or "") if isinstance(result, dict) else ""
            if not provider_order_id:
                uncertain = True
        except RssError as exc:
            if exc.uncertain:
                uncertain = True
                provider_response = {"message": str(exc)[:300], "uncertain": True}
            else:
                try:
                    result = await owlet_client.add_order(22178, post_url, provider_quantity)
                    provider_name = "owlet"
                    provider_response = result if isinstance(result, dict) else {"response": str(result)[:500]}
                    provider_order_id = str(result.get("order") or result.get("order_id") or "") if isinstance(result, dict) else ""
                    if not provider_order_id:
                        uncertain = True
                except OwletError as owlet_exc:
                    uncertain = bool(owlet_exc.uncertain)
                    provider_name = "owlet"
                    provider_response = {"message": str(owlet_exc)[:300], "uncertain": uncertain}

    if provider_order_id:
        await repository.update_x_views_order(
            order_id, status="processing", provider=provider_name,
            provider_order_id=provider_order_id, provider_response=provider_response or {},
        )
        await _notify_super_admin_new_order(
            call.bot, username=call.from_user.username, service=f"𝕏 Views · {delivery.title()} Drip",
            order_id=order_id, post_url=post_url, quantity=quantity,
            unit="views", credits=credits,
        )
        if delivery == "slow":
            started_at = datetime.now(timezone.utc)
            interval_seconds = _slow_drip_batch_interval_seconds(duration_seconds, len(batch_plan))
            delivery_state = {
                "total_views": quantity,
                "remaining_views": quantity - provider_quantity,
                "completed_views": 0,
                "initial_batch_quantity": provider_quantity,
                "batch_plan": batch_plan,
                "batch_interval_seconds": interval_seconds,
                "remaining_batch_plan": batch_plan[1:],
                "next_batch_number": 2,
                "batches": [{
                    "number": 1, "quantity": provider_quantity,
                    "provider": provider_name, "provider_order_id": provider_order_id,
                    "status": "processing", "submitted_at": started_at.isoformat(),
                }],
                "last_status_check_at": None,
            }
            await repository.update_x_views_delivery_state(
                order_id, delivery_state=delivery_state,
                next_batch_at=(order.get("delivery_started_at") or started_at) + timedelta(seconds=interval_seconds),
                provider_response=provider_response or {},
            )
        status_text = (
            "<code>Your X Views order has been submitted.</code>\n\n"
            f"<code>Order ID: {html.escape(order_id[:8].upper())}</code>\n"
            f"<code>Quantity: {quantity:,} views</code>\n"
            f"<code>Cost: 💳 {credits:,} credits</code>\n"
            "<code>Status: Processing</code>"
        )
    elif uncertain:
        await repository.update_x_views_order(
            order_id, status="checking", provider=provider_name,
            provider_response=provider_response or {"uncertain": True},
        )
        status_text = (
            "<code>Your order is being verified.</code>\n\n"
            f"<code>Order reference: {html.escape(order_id[:8].upper())}</code>\n"
            "We are checking the provider response before attempting another submission. "
            "Your credits remain reserved."
        )
    else:
        await repository.update_x_views_order(
            order_id, status="rejected", provider=provider_name,
            provider_response=provider_response or {"message": "Both providers rejected the order"},
        )
        refunded = await repository.refund_x_views_order(
            order_id, reason="Both configured providers rejected the order"
        )
        if refunded:
            status_text = (
                "<code>X Views order failed.</code>\n\n"
                f"<code>Quantity: {quantity:,} views</code>\n"
                f"<code>Cost: 💳 {credits:,} credits</code>\n\n"
                f"<code>💳 {credits:,} credits refunded to your balance.</code>"
            )
        else:
            status_text = (
                "<code>X Views order failed.</code>\n\n"
                f"<code>Quantity: {quantity:,} views</code>\n"
                f"<code>Cost: 💳 {credits:,} credits</code>\n\n"
                "Your refund is being reviewed. Please contact support."
            )

    _pending_x_views.pop(telegram_id, None)
    await _delete_durable_x_views_state(telegram_id)
    await call.message.edit_text(
        status_text, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="Buy 𝕏 Views", callback_data="xviews:open"),
            ],
        ]),
    )

    if provider_order_id:
        try:
            await repository.set_x_views_order_message_id(
                order_id, int(call.message.chat.id), int(call.message.message_id)
            )
        except Exception:
            logger.exception("[X_VIEWS] Could not save original order message reference for %s", order_id[:8])





@router.callback_query(F.data == "super_admin:system")
async def super_admin_system_open(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.message.edit_text(
        "<b>System Management</b>\n\nManage Noyra operations, accounts, credits, campaigns and system health from here.",
        parse_mode=ParseMode.HTML,
        reply_markup=_admin_panel_keyboard(is_super_admin=True),
    )
    await call.answer()


async def _show_super_admin_revenue(target) -> None:
    """Show confirmed revenue with buyer and payment-method navigation."""
    naira = await pool().fetchrow("""SELECT
        COALESCE((SELECT SUM(amount_ngn) FROM paystack_transactions WHERE status='paid'),0)
        + COALESCE((SELECT SUM(amount_ngn) FROM volboo_payment_events WHERE status='processed'),0) total_ngn""")
    crypto = await pool().fetchrow("""SELECT COALESCE(SUM(p.amount),0) AS total_usd FROM payments p
        JOIN payment_intents pi ON pi.id=p.intent_id
        WHERE p.status='swept' AND UPPER(COALESCE(pi.token_symbol,'')) IN ('USDT','USDC','DAI')""")
    body = "\n".join([
        "<b>Noyra AI · Revenue</b>", "",
        "<i>Summary of successfully received payments.</i>", "",
        f"<b>Naira Revenue:</b> ₦{Decimal(str(naira['total_ngn'] or 0)):,.2f}",
        f"<b>Crypto Revenue:</b> USD {Decimal(str(crypto['total_usd'] or 0)):,.2f}",
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="Buyers", callback_data="revenue:buyers"),
         InlineKeyboardButton(style="success",  text="Pay Methods", callback_data="revenue:paymethods")],
        [InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
         InlineKeyboardButton(style="success",  text="← Back", callback_data="super_admin:system")],
    ])
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await target.answer(body, parse_mode=ParseMode.HTML, reply_markup=markup)


def _revenue_keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [
        InlineKeyboardButton(style="success",  text="Revenue", callback_data="super_revenue:open"),
        InlineKeyboardButton(style="success",  text="← Back", callback_data="super_admin:system"),
    ]])


async def _revenue_render(call, body, markup):
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=markup)
    await call.answer()


@router.callback_query(F.data == "revenue:buyers")
async def super_revenue_buyers(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    credits = await pool().fetchval("""SELECT COUNT(DISTINCT telegram_id) FROM (
        SELECT telegram_id FROM paystack_transactions WHERE status='paid' AND purpose='credits'
        UNION ALL SELECT telegram_id FROM volboo_payment_events WHERE status='processed' AND credited_credits>0
        UNION ALL SELECT p.telegram_id FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
          WHERE p.status='swept' AND COALESCE(pi.purpose,'credits')='credits') x""")
    subs = await pool().fetchval("SELECT COUNT(DISTINCT telegram_id) FROM user_subscriptions")
    body = ("<b>Noyra AI · Buyers</b>\n\n<i>Users who purchased credits or subscribed.</i>\n\n"
            f"<b>Credit Buyers:</b> {int(credits or 0):,}\n<b>Subscribers:</b> {int(subs or 0):,}")
    await _revenue_render(call, body, _revenue_keyboard(
        [InlineKeyboardButton(style="success",  text="Credit Buyers", callback_data="revenue:credit_buyers:0"),
         InlineKeyboardButton(style="success",  text="Subscribers", callback_data="revenue:subscribers:0")]))


async def _revenue_buyer_record_content(uid: int, user, page: int = 0):
    rows = await pool().fetch("""SELECT * FROM (
        SELECT 'Paystack' method,credits::BIGINT credits,amount_ngn::NUMERIC ngn,0::NUMERIC crypto,reference ref,paid_at at
          FROM paystack_transactions WHERE telegram_id=$1 AND status='paid' AND purpose='credits'
        UNION ALL SELECT 'Volboo',credited_credits::BIGINT,amount_ngn::NUMERIC,0::NUMERIC,transaction_reference,processed_at
          FROM volboo_payment_events WHERE telegram_id=$1 AND status='processed' AND credited_credits>0
        UNION ALL SELECT 'Crypto · '||UPPER(pi.token_symbol),COALESCE(p.credited_credits,pi.credits)::BIGINT,0::NUMERIC,p.amount::NUMERIC,p.tx_hash,p.created_at
          FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
          WHERE p.telegram_id=$1 AND p.status='swept' AND COALESCE(pi.purpose,'credits')='credits'
        ) h ORDER BY at DESC""", uid)
    page_size = 5
    total_pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(max(0, int(page)), total_pages - 1)
    page_rows = rows[page * page_size:(page + 1) * page_size]
    handle = "@" + str(user.get("username")) if user.get("username") else "Not set"
    name = str(user.get("display_name") or "Noyra User")
    noyra_id = str(user.get("user_id") or "Not available")
    body = [
        "<b>Noyra AI · Buyer Record</b>", "",
        f"<code>Name: {html.escape(name)}\nUsername: {html.escape(handle)}\nNoyra ID: {html.escape(noyra_id)}\nTelegram ID: {uid}</code>", "",
        "<b>Complete Credit Purchase History</b>",
    ]
    for r in page_rows:
        amount = ("₦" + format(Decimal(str(r["ngn"])), ",.2f")) if r["ngn"] else ("USD " + format(Decimal(str(r["crypto"] or 0)), ",.2f"))
        body.append(
            f"<code>{r['at'].strftime('%d %b %Y') if r['at'] else 'Date unavailable'} · {html.escape(str(r['method']))}\n"
            f"{int(r['credits'] or 0):,} credits · {amount}\n"
            f"Ref: {html.escape(str(r['ref'] or 'Not available'))}</code>"
        )
    if not rows:
        body.append("<i>No successful credit purchases found.</i>")
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="← Previous", callback_data=f"revenue:buyer_record:{uid}:{max(0, page - 1)}"),
            InlineKeyboardButton(style="success",  text="Next →", callback_data=f"revenue:buyer_record:{uid}:{min(total_pages - 1, page + 1)}"),
        ],
        [
            InlineKeyboardButton(style="success",  text="Revenue", callback_data="super_revenue:open"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="revenue:credit_buyers:0"),
        ],
    ])
    return "\n\n".join(body), markup


@router.callback_query(F.data.startswith("revenue:buyer_record:"))
async def super_revenue_buyer_record_page(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        _, _, raw_uid, raw_page = str(call.data).split(":")
        uid, page = int(raw_uid), max(0, int(raw_page))
    except (TypeError, ValueError):
        await call.answer("Invalid buyer record page.", show_alert=True)
        return
    user = await repository.find_user_account(str(uid))
    if not user:
        await call.answer("Buyer account not found.", show_alert=True)
        return
    body, markup = await _revenue_buyer_record_content(uid, dict(user), page)
    await _revenue_render(call, body, markup)

@router.callback_query(F.data.startswith("revenue:credit_buyers:"))
async def super_revenue_credit_buyers(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        page = max(0, int(str(call.data).rsplit(":", 1)[1]))
    except (TypeError, ValueError):
        page = 0
    rows = await pool().fetch("""WITH p AS (
        SELECT telegram_id,paid_at at FROM paystack_transactions WHERE status='paid' AND purpose='credits'
        UNION ALL SELECT telegram_id,processed_at FROM volboo_payment_events WHERE status='processed' AND credited_credits>0
        UNION ALL SELECT p.telegram_id,p.created_at
          FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
          WHERE p.status='swept' AND COALESCE(pi.purpose,'credits')='credits')
        SELECT p.telegram_id,COALESCE(t.display_name,'Noyra User') name,t.username,ua.user_id
        FROM p LEFT JOIN telegram_profiles t ON t.telegram_id=p.telegram_id
        LEFT JOIN user_accounts ua ON ua.telegram_id=p.telegram_id
        GROUP BY p.telegram_id,t.display_name,t.username,ua.user_id
        ORDER BY MAX(p.at) DESC LIMIT 8 OFFSET $1""", page * 8)
    body = ["<b>Noyra AI · Credit Buyers</b>", "", "<i>Recent users who purchased credits.</i>", ""]
    buttons = []
    for r in rows:
        name = html.escape(str(r["name"] or "Noyra User"))
        handle = "@" + str(r["username"]) if r["username"] else "Username not set"
        noyra_id = html.escape(str(r["user_id"] or "Not available"))
        body.append(f"<code>{name} · {html.escape(handle)}\nNoyra ID: {noyra_id}</code>")
        body.append("")
    if not rows:
        body.append("<i>No successful credit purchases yet.</i>")
    # Keep both pagination controls visible on every page. At the
    # boundaries, the button stays on the current page.
    previous_page = max(0, page - 1)
    next_page = page + 1 if len(rows) == 8 else page
    buttons.append([
        InlineKeyboardButton(style="success",  text="← Previous", callback_data=f"revenue:credit_buyers:{previous_page}"),
        InlineKeyboardButton(style="success",  text="Next →", callback_data=f"revenue:credit_buyers:{next_page}"),
    ])
    buttons.append([InlineKeyboardButton(style="success",  text="Search Buyer", callback_data="revenue:buyer_search")])
    buttons.append([
        InlineKeyboardButton(style="success",  text="Revenue", callback_data="super_revenue:open"),
        InlineKeyboardButton(style="success",  text="← Back", callback_data="revenue:buyers"),
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    await _revenue_render(call, "\n".join(body), markup)


@router.callback_query(F.data == "revenue:buyer_search")
async def super_revenue_buyer_search(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Open the Credit Buyers search in your private Noyra chat.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "credit_buyer_search"
    await _save_user_workflow_state(int(call.from_user.id))
    await call.message.edit_text(
        "<b>Search Buyer</b>\n\nSend the buyer's username, Noyra ID or Telegram ID.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_revenue_keyboard(
            [InlineKeyboardButton(style="success",  text="← Credit Buyers", callback_data="revenue:credit_buyers:0")]
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith("revenue:subscribers:"))
async def super_revenue_subscribers(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return

    filter_name = str(call.data).rsplit(":", 1)[-1].lower()
    if filter_name not in {"all", "active", "expired"}:
        filter_name = "all"

    rows = await pool().fetch("""SELECT * FROM (
        SELECT DISTINCT ON (s.telegram_id) s.telegram_id,
          COALESCE(t.display_name, 'Noyra User') name,
          t.username, s.plan_name, s.price_usd, s.status, s.expires_at
        FROM user_subscriptions s
        LEFT JOIN telegram_profiles t ON t.telegram_id = s.telegram_id
        ORDER BY s.telegram_id, s.created_at DESC, s.id DESC
        ) latest ORDER BY expires_at DESC, name ASC""")

    now = datetime.now(timezone.utc)
    active_rows = [
        r for r in rows
        if str(r["status"]).lower() == "active"
        and r["expires_at"] is not None
        and r["expires_at"] > now
    ]
    expired_rows = [r for r in rows if r not in active_rows]
    if filter_name == "active":
        shown_rows = active_rows
    elif filter_name == "expired":
        shown_rows = expired_rows
    else:
        shown_rows = rows

    body = [
        "<b>Noyra AI · Subscribers</b>",
        "",
        "<i>Subscription records and status.</i>",
        "",
    ]
    for r in shown_rows:
        name = html.escape(str(r["name"] or "Noyra User"))
        handle = "@" + str(r["username"]) if r["username"] else "Username not set"
        plan = html.escape(str(r["plan_name"] or "Subscription"))
        amount = f"USD {Decimal(str(r['price_usd'] or 0)):,.2f}"
        body.append(f"<code>{name} · {html.escape(handle)}\n{plan} · {amount}</code>")
        body.append("")
    if not shown_rows:
        body.append("<i>No subscribers found in this category.</i>")

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="Active", callback_data="revenue:subscribers:active"),
            InlineKeyboardButton(style="success",  text="Expired", callback_data="revenue:subscribers:expired"),
        ],
        [
            InlineKeyboardButton(style="success",  text="Revenue", callback_data="super_revenue:open"),
            InlineKeyboardButton(style="success",  text="← Back", callback_data="revenue:buyers"),
        ],
    ])
    await _revenue_render(call, "\n".join(body), markup)


@router.callback_query(F.data.startswith("revenue:subscriber:"))
async def super_revenue_subscriber_record(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.",show_alert=True); return
    try: uid=int(str(call.data).rsplit(":",1)[1])
    except (TypeError,ValueError): await call.answer("Invalid subscriber.",show_alert=True); return
    user=await pool().fetchrow("""SELECT COALESCE(t.display_name,'Noyra User') name,t.username FROM user_accounts u
        LEFT JOIN telegram_profiles t ON t.telegram_id=u.telegram_id WHERE u.telegram_id=$1""",uid)
    if not user: await call.answer("Subscriber not found.",show_alert=True); return
    rows=await pool().fetch("""SELECT plan_name,price_usd,daily_allowance,status,starts_at,expires_at
        FROM user_subscriptions WHERE telegram_id=$1 ORDER BY created_at DESC,id DESC LIMIT 10""",uid)
    body=["<b>Noyra AI · Subscriber Record</b>","",
      f"<code>Name: {html.escape(str(user['name']))}\nUsername: {html.escape('@'+str(user['username']) if user['username'] else 'Not set')}\nTelegram ID: {uid}</code>","",
      "<b>Subscription History</b>"]
    for r in rows:
        status="Active" if r["status"]=="active" and r["expires_at"]>datetime.now(timezone.utc) else str(r["status"]).title()
        body.append(f"<code>{html.escape(str(r['plan_name']))} · {status}\nPrice: USD {Decimal(str(r['price_usd'] or 0)):,.2f} · {int(r['daily_allowance'] or 0):,}/day\nStarted: {r['starts_at'].strftime('%d %b %Y')}\nExpires: {r['expires_at'].strftime('%d %b %Y')}</code>")
    await _revenue_render(call,"\n".join(body),_revenue_keyboard(
      [InlineKeyboardButton(style="success", text="← Subscribers",callback_data="revenue:subscribers:0")],
      [InlineKeyboardButton(style="success", text="Buyers",callback_data="revenue:buyers")]))


@router.callback_query(F.data == "revenue:paymethods")
async def super_revenue_pay_methods(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.",show_alert=True); return
    p=await pool().fetchrow("SELECT COUNT(*) n,COALESCE(SUM(amount_ngn),0) total FROM paystack_transactions WHERE status='paid'")
    v=await pool().fetchrow("SELECT COUNT(*) n,COALESCE(SUM(amount_ngn),0) total FROM volboo_payment_events WHERE status='processed'")
    c=await pool().fetchrow("""SELECT COUNT(*) n,COALESCE(SUM(p.amount),0) total FROM payments p
        JOIN payment_intents pi ON pi.id=p.intent_id WHERE p.status='swept'
        AND UPPER(COALESCE(pi.token_symbol,'')) IN ('USDT','USDC','DAI')""")
    body=("<b>Noyra AI · Pay Methods</b>\n\n<i>Successfully received payments by method.</i>\n\n"
      f"<b>Naira Pay · Paystack</b>\n<code>{int(p['n']):,} payments · ₦{Decimal(str(p['total'])):,.2f}</code>\n\n"
      f"<b>Naira Pay · Volboo</b>\n<code>{int(v['n']):,} payments · ₦{Decimal(str(v['total'])):,.2f}</code>\n\n"
      f"<b>Crypto Pay</b>\n<code>{int(c['n']):,} payments · USD {Decimal(str(c['total'])):,.2f}</code>")
    await _revenue_render(call,body,_revenue_keyboard(
      [InlineKeyboardButton(style="success", text="View Naira Payments",callback_data="revenue:paymethod:naira"),
       InlineKeyboardButton(style="success", text="View Crypto Payments",callback_data="revenue:paymethod:crypto")]))


@router.callback_query(F.data.startswith("revenue:paymethod:"))
async def super_revenue_pay_method_history(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.",show_alert=True); return
    method=str(call.data).rsplit(":",1)[1]
    if method=="naira":
        rows=await pool().fetch("""SELECT * FROM (
          SELECT 'Paystack' method,amount_ngn amount,reference ref,telegram_id,paid_at at FROM paystack_transactions WHERE status='paid'
          UNION ALL SELECT 'Volboo',amount_ngn,transaction_reference,telegram_id,processed_at FROM volboo_payment_events WHERE status='processed'
          ) x ORDER BY at DESC LIMIT 20""")
        title,currency="Naira Payments","₦"
    elif method=="crypto":
        rows=await pool().fetch("""SELECT UPPER(pi.token_symbol) method,p.amount,p.tx_hash ref,p.telegram_id,p.created_at at
          FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
          WHERE p.status='swept' AND UPPER(COALESCE(pi.token_symbol,'')) IN ('USDT','USDC','DAI')
          ORDER BY p.created_at DESC LIMIT 20""")
        title,currency="Crypto Payments","USD "
    else: await call.answer("Invalid payment method.",show_alert=True); return
    body=[f"<b>Noyra AI · {title}</b>","","<i>Latest 20 successful payments.</i>",""]
    for r in rows:
        body.append(f"<code>{html.escape(str(r['method']))} · {currency}{Decimal(str(r['amount'] or 0)):,.2f}\nTelegram ID: {int(r['telegram_id'])}\nRef: {html.escape(str(r['ref']))}</code>")
    if not rows: body.append("<i>No successful payments found.</i>")
    await _revenue_render(call,"\n".join(body),_revenue_keyboard(
      [InlineKeyboardButton(style="success", text="← Pay Methods",callback_data="revenue:paymethods")]))


@router.callback_query(F.data == "super_revenue:open")
async def super_admin_revenue_open(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await _show_super_admin_revenue(call)
    await call.answer()

@router.callback_query(F.data == "user_dashboard:open")
async def user_dashboard_open(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role == "user":
        dashboard_data = await _user_dashboard_data(call.from_user.id)
        await call.message.edit_text(
            await _user_dashboard_text(
                call.from_user.id,
                _display_name_from_user(call.from_user),
                dashboard_data=dashboard_data,
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=await _creator_home_keyboard(
                call.from_user.id,
                has_active_subscription=bool(dashboard_data[2]),
            ),
        )
        await call.answer()
    elif role in {"admin", "super_admin"}:
        await _render_admin_home(call, role=role)
        await call.answer()
    else:
        await call.answer("Your account is unavailable.", show_alert=True)




def _gas_transaction_url(quote: dict[str, Any], tx_hash: str) -> str:
    explorer = str(quote.get("explorer_url") or "").rstrip("/")
    if not explorer or not tx_hash:
        return ""
    if str(quote.get("asset") or "").upper() == "SOL":
        cluster = "devnet" if "devnet" in str(quote.get("network") or "").lower() else "mainnet-beta"
        suffix = f"?cluster={cluster}" if cluster != "mainnet-beta" else ""
        return f"{explorer}/tx/{tx_hash}{suffix}"
    if str(quote.get("asset") or "").upper() == "TON":
        return f"{explorer}/{tx_hash}"
    return f"{explorer}/tx/{tx_hash}"

def _gas_purchase_complete_message(
    quote: dict[str, Any], balance: Decimal, receipt_url: str
) -> str:
    actual_fee = quote.get("actual_network_fee_native")
    lines = [
        "<b>Gas Purchase Complete</b>",
        "",
        "Your Gas has been delivered successfully.",
        "",
        "<b>Delivered</b>",
        f"<code>{html.escape(format_native_amount(quote['native_amount']))} {html.escape(str(quote['asset']))}</code>",
        "",
        "<b>Network</b>",
        f"<code>{html.escape(str(quote['network']))}</code>",
    ]
    if actual_fee is not None:
        lines.extend([
            "<b>Actual Network Fee</b>",
            f"<code>{html.escape(format_native_amount(actual_fee))} {html.escape(str(quote['asset']))}</code>",
        ])
    lines.extend([
        "",
        "<b>Total Debited</b>",
        f"<code>${Decimal(str(quote.get('actual_total_debit_usd') or quote['total_debit_usd'])):,.2f} USD</code>",
        "<b>Available Gas Balance</b>",
        f"<code>${balance:,.2f} USD</code>",
        "",
        f'<a href="{html.escape(receipt_url, quote=True)}">Your Gas Receipt</a>',
    ])
    return "\n".join(lines)


async def _notify_gas_purchase_buyer(
    bot: Bot, quote: dict[str, Any], message: Message | None = None
) -> bool:
    quote_id = str(quote["id"])
    if not await gas_service.claim_purchase_alert(quote_id, "buyer"):
        return False
    telegram_id = int(quote["telegram_id"])
    try:
        balance = await gas_service.get_balance(telegram_id)
        receipt_token = await get_or_create_receipt_token(quote_id, balance)
        receipt_url = f"https://receipts.trenchalphadao.xyz/r/{receipt_token}"
        receipt_text = _gas_purchase_complete_message(quote, balance, receipt_url)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
        ]])

        target_chat_id = message.chat.id if message is not None else quote.get("telegram_chat_id")
        target_message_id = message.message_id if message is not None else quote.get("telegram_message_id")
        if target_chat_id is not None and target_message_id is not None:
            try:
                await bot.edit_message_text(
                    receipt_text,
                    chat_id=int(target_chat_id),
                    message_id=int(target_message_id),
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.warning(
                    "[GAS] Could not edit the original purchase message for quote %s; sending receipt fallback",
                    quote_id,
                    exc_info=True,
                )
                await bot.send_message(
                    telegram_id, receipt_text, parse_mode=ParseMode.HTML,
                    reply_markup=keyboard, disable_web_page_preview=True,
                )
        else:
            await bot.send_message(
                telegram_id, receipt_text, parse_mode=ParseMode.HTML,
                reply_markup=keyboard, disable_web_page_preview=True,
            )
        await gas_service.finish_purchase_alert(quote_id, "buyer", True)
        return True
    except Exception:
        await gas_service.finish_purchase_alert(quote_id, "buyer", False)
        logger.exception("[GAS] Buyer purchase alert failed for Telegram ID %s", telegram_id)
        return False


async def _notify_gas_purchase_admins(bot: Bot, quote: dict[str, Any]) -> bool:
    quote_id = str(quote["id"])
    if not await gas_service.claim_purchase_alert(quote_id, "admin"):
        return False
    admin_ids = sorted(get_settings().super_admin_ids)
    if not admin_ids:
        await gas_service.finish_purchase_alert(quote_id, "admin", True)
        return True
    tx_hash = str(quote.get("tx_hash") or "")
    explorer = str(quote.get("explorer_url") or "").rstrip("/")
    tx_link = f'<a href="{html.escape(_gas_transaction_url(quote, tx_hash), quote=True)}">Open Transaction</a>' if tx_hash else "Transaction confirmed"
    message = (
        "<b>Native Gas Purchase</b>\n\n"
        f"<b>Buyer:</b> <code>{int(quote['telegram_id'])}</code>\n"
        f"<b>Asset:</b> <code>{html.escape(str(quote['asset']))}</code>\n"
        f"<b>Network:</b> <code>{html.escape(str(quote['network']))}</code>\n"
        f"<b>Delivered:</b> <code>{html.escape(format_native_amount(quote['native_amount']))} {html.escape(str(quote['asset']))}</code>\n"
        f"<b>Total debit:</b> <code>${Decimal(str(quote.get('actual_total_debit_usd') or quote['total_debit_usd'])):,.2f} USD</code>\n"
        f"{tx_link}"
    )
    all_sent = True
    for admin_id in admin_ids:
        try:
            await bot.send_message(
                int(admin_id), message, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="Gas Buyers", callback_data="gas:buyers"),
                    InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                ]]),
                disable_web_page_preview=True,
            )
        except Exception:
            all_sent = False
            logger.exception("[GAS] Super Admin purchase alert failed for %s", admin_id)
    await gas_service.finish_purchase_alert(quote_id, "admin", all_sent)
    return all_sent


async def gas_reconciliation_worker(
    bot: Bot, *, shard_id: int = 0, shard_count: int = 1
) -> None:
    """Recover Gas purchases using one-minute critical and five-minute cleanup passes.

    Each Railway worker service owns a deterministic UUID-hash shard. Database claims
    remain the final concurrency guard; a shard never intentionally scans another shard.
    """
    shard_count = max(1, int(shard_count))
    shard_id = int(shard_id)
    if shard_id < 0 or shard_id >= shard_count:
        raise ValueError("Gas worker shard_id must be within shard_count")
    iteration = 0
    logger.info("[GAS] Reconciliation worker started shard=%s/%s", shard_id + 1, shard_count)
    while True:
        try:
            # Paystack-paid native Gas orders are fulfilled from durable DB state.
            # The quote's tx hash is persisted before broadcast, so retries never resend it.
            await pool().execute(
                """UPDATE paystack_transactions pt
                   SET fulfilled_at=NOW(),fulfillment_claimed_at=NULL,updated_at=NOW()
                   FROM gas_purchase_quotes q
                   WHERE pt.gas_quote_id=q.id AND pt.purpose='gas_native'
                     AND pt.status='paid' AND pt.fulfilled_at IS NULL
                     AND q.status='completed'
                     AND mod((hashtext(pt.id::text)::bigint + 2147483648), $1)=$2""",
                shard_count, shard_id,
            )
            paid_orders = await pool().fetch(
                """WITH candidates AS (
                       SELECT pt.id FROM paystack_transactions pt
                       JOIN gas_purchase_quotes q ON q.id=pt.gas_quote_id
                       WHERE pt.purpose='gas_native' AND pt.status='paid'
                         AND pt.fulfilled_at IS NULL AND pt.fulfillment_failed_at IS NULL
                         AND q.status IN ('payment_pending','paid_reserved')
                         AND (pt.fulfillment_claimed_at IS NULL
                              OR pt.fulfillment_claimed_at<NOW()-INTERVAL '5 minutes')
                         AND mod((hashtext(pt.id::text)::bigint + 2147483648), $1)=$2
                       ORDER BY pt.paid_at ASC LIMIT 5
                       FOR UPDATE OF pt SKIP LOCKED
                   )
                   UPDATE paystack_transactions pt
                   SET fulfillment_claimed_at=NOW(),updated_at=NOW()
                   FROM candidates c WHERE pt.id=c.id
                   RETURNING pt.*""",
                shard_count, shard_id,
            )
            for payment in paid_orders:
                telegram_id = int(payment["telegram_id"])
                quote_id = str(payment["gas_quote_id"])
                try:
                    quote = await gas_service.reserve_paid_native_purchase(
                        telegram_id, quote_id, str(payment["reference"])
                    )
                    if str(quote["status"]) == "completed":
                        await pool().execute(
                            "UPDATE paystack_transactions SET fulfilled_at=NOW(),fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1",
                            payment["id"],
                        )
                        continue
                    if str(quote["status"]) == "broadcast":
                        # Existing chain reconciliation owns this transaction.
                        await pool().execute(
                            "UPDATE paystack_transactions SET fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1",
                            payment["id"],
                        )
                        continue
                    estimate = NativeTransferEstimate(
                        asset=str(quote["asset"]), network=str(quote["network"]),
                        chain_id=int(quote["chain_id"]),
                        explorer_url=str(quote.get("explorer_url") or ""),
                        wallet_address=str(quote.get("wallet_address") or ""),
                        destination_address=str(quote["destination_address"]),
                        gas_limit=int(quote["gas_limit"]),
                        max_fee_per_gas=int(quote["max_fee_per_gas"]),
                        network_fee_native=Decimal(str(quote["native_network_fee"])),
                        network_fee_usd=Decimal(str(quote["network_fee_usd"])),
                    )

                    async def persist_paid_transfer(tx_hash: str, encrypted_signed_tx: str) -> None:
                        await gas_service.mark_purchase_broadcast(
                            telegram_id, quote_id, tx_hash, encrypted_signed_tx
                        )

                    result = await native_gas_adapter.broadcast_transfer(
                        str(quote["asset"]), str(quote["destination_address"]),
                        Decimal(str(quote["native_amount"])), estimate,
                        persist_before_broadcast=persist_paid_transfer,
                    )
                    completed = await gas_service.complete_purchase(
                        telegram_id, quote_id, result.tx_hash, result.network_fee_native
                    )
                    await pool().execute(
                        """UPDATE paystack_transactions SET fulfilled_at=NOW(),
                           fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1""",
                        payment["id"],
                    )
                    await _notify_gas_purchase_buyer(bot, completed)
                    await _notify_gas_purchase_admins(bot, completed)
                except GasNetworkError as exc:
                    if exc.definitive_failure:
                        await pool().execute(
                            """UPDATE gas_purchase_quotes SET status='failed',failure_reason=$2,
                               reconcile_claimed_at=NULL,updated_at=NOW()
                               WHERE id=$1 AND status IN ('paid_reserved','broadcast')""",
                            uuid.UUID(quote_id), str(exc)[:500],
                        )
                        await pool().execute(
                            """UPDATE paystack_transactions SET fulfillment_failed_at=NOW(),
                               fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1""",
                            payment["id"],
                        )
                        try:
                            await bot.send_message(
                                telegram_id,
                                "<b>Your Naira payment was verified, but the native Gas transfer needs manual review.</b>\n\n"
                                "Your payment is recorded safely. Please contact Noyra Support; no duplicate transfer or automatic USD credit was created.",
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            logger.exception("[GAS] Could not notify user about paid transfer failure %s", quote_id)
                    else:
                        await pool().execute(
                            "UPDATE paystack_transactions SET fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1",
                            payment["id"],
                        )
                        logger.warning("[GAS] Paid native transfer %s remains pending reconciliation: %s", quote_id, exc)
                except Exception:
                    await pool().execute(
                        "UPDATE paystack_transactions SET fulfillment_claimed_at=NULL,updated_at=NOW() WHERE id=$1",
                        payment["id"],
                    )
                    logger.exception("[GAS] Paid native Gas fulfilment failed for quote %s", quote_id)
            if iteration % 5 == 0:
                stale_gas_deposits = await pool().fetch(
                    """SELECT pi.id,pi.telegram_id
                       FROM payment_intents pi
                       JOIN payments p ON p.intent_id=pi.id
                       WHERE pi.purpose='gas' AND pi.status='sweeping'
                         AND p.status IN ('sweep_failed','sweeping')
                         AND p.updated_at < NOW()-INTERVAL '10 minutes'
                         AND mod((hashtext(pi.id::text)::bigint + 2147483648), $1)=$2
                       ORDER BY p.updated_at ASC LIMIT 10""",
                    shard_count, shard_id,
                )
            if iteration % 5 == 0:
                for deposit_intent in stale_gas_deposits:
                    try:
                        await payment_service.check_payment(
                            int(deposit_intent["telegram_id"]), str(deposit_intent["id"])
                        )
                    except PaymentError as exc:
                        logger.info(
                            "[GAS] Deposit sweep %s remains pending reconciliation: %s",
                            deposit_intent["id"], exc,
                        )
                    except Exception:
                        logger.exception(
                            "[GAS] Deposit sweep recovery failed for intent %s",
                            deposit_intent["id"],
                        )
            stale = (
                await gas_service.claim_stale_reserved_purchase_quotes(
                    10, shard_id=shard_id, shard_count=shard_count
                )
                if iteration % 5 == 0 else []
            )
            for quote in stale:
                telegram_id = int(quote["telegram_id"])
                quote_id = str(quote["id"])
                try:
                    balance = await gas_service.refund_purchase(
                        telegram_id, quote_id,
                        "The purchase was not broadcast before its reservation expired.",
                        confirmed_failure=True,
                    )
                    await bot.send_message(
                        telegram_id,
                        "<b>Gas purchase reservation expired and was refunded.</b>\n\n"
                        f"<b>Available Gas balance:</b> <code>${balance:,.2f} USD</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                        ]]),
                    )
                except Exception:
                    logger.exception("[GAS] Stale reservation refund failed for quote %s", quote_id)
            pending = await gas_service.claim_pending_purchase_quotes(
                10, shard_id=shard_id, shard_count=shard_count
            )
            for quote in pending:
                quote_id = str(quote["id"])
                telegram_id = int(quote["telegram_id"])
                try:
                    estimate = NativeTransferEstimate(
                        asset=str(quote["asset"]),
                        network=str(quote["network"]),
                        chain_id=int(quote["chain_id"]),
                        explorer_url=str(quote.get("explorer_url") or ""),
                        wallet_address=str(quote.get("wallet_address") or ""),
                        destination_address=str(quote["destination_address"]),
                        gas_limit=int(quote["gas_limit"]),
                        max_fee_per_gas=int(quote["max_fee_per_gas"]),
                        network_fee_native=Decimal(str(quote["native_network_fee"])),
                        network_fee_usd=Decimal(str(quote["network_fee_usd"])),
                    )
                    result = await native_gas_adapter.reconcile_saved_transfer(
                        str(quote["asset"]), str(quote["destination_address"]),
                        Decimal(str(quote["native_amount"])), str(quote["tx_hash"]),
                        str(quote["encrypted_signed_tx"]), estimate,
                    )
                    if result is None:
                        await gas_service.release_purchase_reconciliation_claim(telegram_id, quote_id)
                        continue
                    completed = await gas_service.complete_purchase(
                        telegram_id, quote_id, result.tx_hash, result.network_fee_native
                    )
                    await _notify_gas_purchase_buyer(bot, completed)
                    await _notify_gas_purchase_admins(bot, completed)
                except GasNetworkError as exc:
                    if exc.definitive_failure:
                        try:
                            balance = await gas_service.refund_purchase(
                                telegram_id, quote_id, str(exc), confirmed_failure=True,
                                actual_network_fee_native=exc.actual_network_fee_native,
                            )
                            await bot.send_message(
                                telegram_id,
                                "<b>Gas transaction failed and was refunded.</b>\n\n"
                                f"{html.escape(str(exc))}\n"
                                + (f"<b>Network fee paid:</b> <code>{format_native_amount(exc.actual_network_fee_native)} {html.escape(str(quote['asset']))}</code>\n" if exc.actual_network_fee_native > 0 else "")
                                + f"<b>Available Gas balance:</b> <code>${balance:,.2f} USD</code>",
                                parse_mode=ParseMode.HTML,
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                                ]]),
                            )
                        except Exception:
                            logger.exception("[GAS] Recovery refund failed for quote %s", quote_id)
                            await gas_service.release_purchase_reconciliation_claim(telegram_id, quote_id)
                    else:
                        await gas_service.release_purchase_reconciliation_claim(telegram_id, quote_id)
                except Exception:
                    logger.exception("[GAS] Could not reconcile pending purchase %s", quote_id)
                    await gas_service.release_purchase_reconciliation_claim(telegram_id, quote_id)
            completed_unnotified = await gas_service.list_unnotified_completed_purchases(
                20, shard_id=shard_id, shard_count=shard_count
            )
            for completed_quote in completed_unnotified:
                await _notify_gas_purchase_buyer(bot, completed_quote)
                await _notify_gas_purchase_admins(bot, completed_quote)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[GAS] Reconciliation worker iteration failed")
        iteration += 1
        await asyncio.sleep(60)


@router.callback_query(F.data == "gas:open")
async def gas_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Gas is available to user accounts.", show_alert=True)
        return
    try:
        balance = await gas_service.get_balance(call.from_user.id)
    except Exception:
        logger.exception("[GAS] Could not load balance for Telegram ID %s", call.from_user.id)
        await call.answer("Gas is temporarily unavailable. Please try again.", show_alert=True)
        return
    await _gas_edit_text(call.message,
        "<b>Noyra Gas</b>\n\n"
        f"<b>Available Balance:</b> <code>${balance:,.2f} USD</code>\n\n"
        "Keep a separate USD balance for native network gas.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Deposit", callback_data="gas:deposit"),
                InlineKeyboardButton(style="success",  text="Buy Gas", callback_data="gas:buy"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")],
        ]),
    )
    await call.answer()


async def _gas_purchase_disabled_alert(call: CallbackQuery) -> bool:
    settings = get_settings()
    # Keep the paused-worker response immediate. Do not perform a Neon-backed
    # role lookup before answering: callback middleware may silently acknowledge
    # slow callbacks, which hides the alert from regular users.
    if not bool(getattr(settings, "GAS_WORKER_ENABLED", False)):
        await call.answer("Noyra Gas Fee Purchase is Coming soon...", show_alert=True)
        return True

    role = await role_for(call.from_user.id)
    if bool(settings.GAS_NATIVE_PURCHASES_ENABLED):
        return False
    if role == "super_admin" and settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY:
        return False
    message = (
        "Super Admin bypass is available only in testnet mode."
        if role == "super_admin"
        else "Noyra Gas Fee Purchase is Coming soon..."
    )
    await call.answer(message, show_alert=True)
    return True


@router.callback_query(F.data == "gas:deposit")
async def gas_deposit_start(call: CallbackQuery):
    if await _gas_purchase_disabled_alert(call):
        return
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Gas deposits are available to user accounts.", show_alert=True)
        return
    telegram_id = int(call.from_user.id)
    _pending_gas_deposits.discard(telegram_id)
    _pending_gas_deposit_messages.pop(telegram_id, None)
    current_gas_rate = await gas_naira_per_usd()
    await _gas_edit_text(call.message,
        "<b>Deposit USD Gas</b>\n\n"
        f"Choose an amount. ₦{current_gas_rate:,.4f} = $1",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="₦500", callback_data="gas:amount:500"),
                InlineKeyboardButton(style="success",  text="₦1,000", callback_data="gas:amount:1000"),
            ],
            [InlineKeyboardButton(style="success",  text="Custom", callback_data="gas:amount:custom")],
            [
                InlineKeyboardButton(style="success",  text="₦2,500", callback_data="gas:amount:2500"),
                InlineKeyboardButton(style="success",  text="₦5,000", callback_data="gas:amount:5000"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("gas:amount:"))
async def gas_deposit_amount_choice(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Gas deposits are available to user accounts.", show_alert=True)
        return
    if await _gas_purchase_disabled_alert(call):
        return
    telegram_id = int(call.from_user.id)
    choice = str(call.data.rsplit(":", 1)[-1])
    if choice == "custom":
        _pending_gas_deposits.add(telegram_id)
        _pending_gas_deposit_messages[telegram_id] = {
            "chat_id": int(call.message.chat.id),
            "message_id": int(call.message.message_id),
        }
        await _gas_edit_text(call.message,
            "<b>Custom Gas Deposit</b>\n\nEnter an amount in ₦.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:deposit")
            ]]),
        )
        await call.answer()
        return
    if choice not in {"500", "1000", "2500", "5000"}:
        await call.answer("Invalid deposit amount.", show_alert=True)
        return
    naira_amount = Decimal(choice)
    current_gas_rate = await gas_naira_per_usd()
    usd_amount = naira_to_usd(naira_amount, rate=current_gas_rate)
    naira_credit_usd = usd_amount
    await _gas_edit_text(call.message,
        "<b>Choose Gas Deposit Method</b>\n\n"
        f"USD value: <code>${usd_amount:,.2f}</code>\n"
        f"Naira payment: <code>₦{int(naira_amount):,}</code> · Gas credit: <code>${naira_credit_usd:,.2f}</code>\n\n"
        "Choose how you want to pay.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Naira", callback_data=f"gas:naira:{format(usd_amount, 'f')}"),
            InlineKeyboardButton(style="success",  text="Crypto", callback_data=f"gas:crypto:{format(usd_amount, 'f')}"),
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "gas:cancel_input")
async def gas_cancel_input(call: CallbackQuery):
    _pending_gas_deposits.discard(int(call.from_user.id))
    _pending_gas_deposit_messages.pop(int(call.from_user.id), None)
    await _gas_edit_text(call.message,
        "<b>Gas deposit cancelled.</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("gas:naira:"))
async def gas_choose_naira(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    if await _gas_purchase_disabled_alert(call):
        return
    try:
        usd_amount = normalize_usd(call.data.rsplit(":", 1)[-1])
        if usd_amount > Decimal("100000000"):
            raise GasError("The maximum Gas deposit is $100,000,000.")
        current_gas_rate = await gas_naira_per_usd()
        amount_ngn = int((usd_amount * current_gas_rate).to_integral_value(rounding="ROUND_DOWN"))
        if amount_ngn < 1:
            raise GasError("The Naira equivalent is below ₦1. Choose a larger amount or use Crypto.")
        credited_usd = naira_to_usd(amount_ngn, rate=current_gas_rate)
        checkout = await paystack_service.create_gas_checkout(call.from_user.id, amount_ngn, rate=current_gas_rate)
    except (GasError, PaystackError, ValueError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    if checkout.get("checkout_type") == "hosted":
        checkout_text = (
            "<code>Naira Pay · USD Gas Deposit</code>\n\n"
            f"<b>USD Gas credit:</b> <code>${credited_usd:,.2f}</code>\n"
            f"<b>Pay:</b> <code>₦{amount_ngn:,}</code>\n"
            f"<code>Conversion rate: ₦{current_gas_rate:,.4f} = $1 USD</code>\n\n"
            "Complete your secure Paystack checkout below."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Complete Payment", url=checkout["authorization_url"])],
            [
                InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"gas:naira_close:{checkout['reference']}"),
            ],
        ])
    else:
        checkout_text = (
            "<b>Naira Pay · USD Gas</b>\n\n"
            f"<b>Credit:</b> <code>${credited_usd:,.2f}</code>\n"
            f"<b>Pay:</b> <code>₦{amount_ngn:,}</code>\n\n"
            f"<b>Bank:</b> <code>{html.escape(str(checkout['bank_name']))}</code>\n"
            f"<b>Name:</b> <code>{html.escape(str(checkout['account_name']))}</code>\n"
            f"<b>Account:</b> <code>{html.escape(str(checkout['account_number']))}</code>\n\n"
            f"<b>Expires:</b> <code>{checkout['account_expires_at'].strftime('%H:%M UTC')}</code>\n\n"
            "<code>Gas is credited after payment verification.</code>"
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"gas:naira_close:{checkout['reference']}"),
        ]])
    await _gas_edit_text(call.message,
        checkout_text, parse_mode=ParseMode.HTML, reply_markup=keyboard,
        disable_web_page_preview=True,
    )
    await paystack_service.attach_checkout_message(
        checkout["reference"], call.message.chat.id, call.message.message_id
    )
    await call.answer()



@router.callback_query(F.data.startswith("gas:naira_close:"))
async def gas_naira_close_checkout(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    reference = call.data.rsplit(":", 1)[-1]
    try:
        checkout = await paystack_service.close_checkout(call.from_user.id, reference)
    except PaystackError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    if str(checkout.get("status") or "") == "paid":
        await call.answer("This payment has already been completed.", show_alert=True)
        return
    await _gas_edit_text(call.message,
        "<b>Gas Naira checkout closed.</b>\n\nNo USD Gas was credited.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
        ]]),
    )
    await call.answer("Checkout closed.")


@router.callback_query(F.data.startswith("gas:crypto:"))
async def gas_choose_crypto(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    if await _gas_purchase_disabled_alert(call):
        return
    try:
        usd_amount = normalize_usd(call.data.rsplit(":", 1)[-1])
        if usd_amount > Decimal("100000000"):
            raise GasError("The maximum Gas deposit is $100,000,000.")
        methods = await payment_service.list_methods(enabled_only=True)
    except (GasError, PaymentError, ValueError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    if not methods:
        await call.answer("No crypto payment networks are currently enabled.", show_alert=True)
        return
    rows = []
    ordered = sorted(methods, key=lambda m: (str(m.get("token_symbol") or ""), str(m.get("network_name") or "")))
    for i in range(0, len(ordered), 2):
        rows.append([
            InlineKeyboardButton(style="success", 
                text=_payment_method_button_label(method),
                callback_data=f"gas:method:{format(usd_amount, 'f')}:{int(method['id'])}",
            )
            for method in ordered[i:i+2]
        ])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:open")])
    await _gas_edit_text(call.message,
        "<b><code>Crypto Pay · USD Gas Deposit</code></b>\n\n"
        "<b><code>USD Gas:</code></b>\n"
        f"<code>${usd_amount:,.2f}</code>\n\n"
        "<code>Select the Network and asset you wanna deposit with.</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("gas:method:"))
async def gas_create_crypto_checkout(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    if await _gas_purchase_disabled_alert(call):
        return
    try:
        _, _, usd_text, method_text = call.data.split(":")
        usd_amount = normalize_usd(usd_text)
        method_id = int(method_text)
        intent = await payment_service.create_gas_intent(call.from_user.id, usd_amount, method_id)
    except (ValueError, GasError, PaymentError) as exc:
        await call.answer(str(exc)[:180], show_alert=True)
        return
    method = intent["method"]
    expires = intent.get("expires_at")
    expires_text = expires.strftime("%d %b %Y, %H:%M UTC") if expires else "30 minutes"
    await _gas_edit_text(call.message,
        "<b>Crypto Pay · USD Gas Deposit</b>\n\n"
        f"<b>Deposit:</b> <code>{html.escape(str(intent['display_amount']))} {html.escape(str(method['token_symbol']))}</code>\n"
        f"<b>Network:</b> <code>{html.escape(str(method['network_name']))}</code>\n"
        f"<b>USD Gas value:</b> <code>${html.escape(str(intent['display_usd']))}</code>\n\n"
        f"<b>Deposit address:</b>\n<code>{html.escape(str(intent['deposit_address']))}</code>\n\n"
        f"<b>Expires:</b> <code>{html.escape(expires_text)}</code>\n"
        "Send the exact token amount on the selected network. Your USD Gas is credited only after the funds are swept to Treasury.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="I Paid", callback_data=f"gas:check:{intent['id']}")],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"gas:cancel:{intent['id']}")],
        ]),
        disable_web_page_preview=True,
    )
    await call.answer()


@router.callback_query(F.data.startswith("gas:cancel:"))
async def gas_cancel_crypto_checkout(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    intent_id = call.data.rsplit(":", 1)[-1]
    intent = await payment_service.get_intent(call.from_user.id, intent_id)
    if not intent or str(intent.get("purpose") or "") != "gas":
        await call.answer("Gas checkout not found.", show_alert=True)
        return
    try:
        await payment_service.cancel_intent(call.from_user.id, intent_id)
    except PaymentError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    await _gas_edit_text(call.message,
        "<b>Gas crypto checkout closed.</b>\n\n"
        "If you already sent funds, do not create another deposit. Contact Support so the payment can be checked.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
        ]]),
    )
    await call.answer("Checkout closed.")


@router.callback_query(F.data.startswith("gas:check:"))
async def gas_check_crypto_payment(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This checkout belongs to a user account.", show_alert=True)
        return
    intent_id = call.data.rsplit(":", 1)[-1]
    intent = await payment_service.get_intent(call.from_user.id, intent_id)
    if not intent or str(intent.get("purpose") or "") != "gas":
        await call.answer("Gas checkout not found.", show_alert=True)
        return
    await call.answer("Checking the network…")
    await _gas_edit_text(call.message,
        "<b>Checking Gas deposit…</b>\nPlease wait while Noyra verifies the payment and Treasury sweep.",
        parse_mode=ParseMode.HTML,
    )
    try:
        result = await payment_service.check_payment(call.from_user.id, intent_id)
    except PaymentError as exc:
        await _gas_edit_text(call.message,
            "<b>Gas deposit not confirmed yet.</b>\n"
            f"{html.escape(str(exc))}\n\n"
            "Your Gas balance has not been credited.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:check:{intent_id}")],
                [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
            ]),
        )
        return
    except Exception:
        logger.exception("[GAS] Crypto payment check failed for Telegram ID %s", call.from_user.id)
        await _gas_edit_text(call.message,
            "<b>Couldn't check the Gas deposit.</b>\nPlease retry shortly. Your balance remains unchanged until verification and sweep complete.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:check:{intent_id}")],
                [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
            ]),
        )
        return
    if result.get("already_paid") or result.get("sweep_tx_hash"):
        balance = await gas_service.get_balance(call.from_user.id)
        tx_hash = str(result.get("sweep_tx_hash") or "").strip()
        explorer = str(intent.get("explorer_url") or "").rstrip("/")
        tx_link = f'<b>Treasury sweep:</b> <a href="{html.escape(explorer + "/tx/" + tx_hash, quote=True)}">Open transaction</a>' if tx_hash and explorer else ""
        received = str(result.get("amount") or intent.get("gas_amount_usd") or "")
        await _gas_edit_text(call.message,
            "<b>Gas Deposit Confirmed</b>\n\n"
            f"<b>Received:</b> <code>{html.escape(received)} {html.escape(str(result.get('symbol') or intent.get('token_symbol') or 'USD'))}</code>\n"
            f"<b>Available balance:</b> <code>${balance:,.2f} USD</code>\n"
            + (tx_link if tx_link else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
            disable_web_page_preview=True,
        )
    elif result.get("pending_confirmations"):
        current = int(result.get("current_confirmations") or 0)
        required = int(result.get("required_confirmations") or 0)
        confirmed_amount = html.escape(str(result.get("confirmed_amount") or "0"))
        pending_amount = html.escape(str(result.get("pending_amount") or "0"))
        symbol = html.escape(str(result.get("symbol") or intent.get("token_symbol") or "USD"))
        await _gas_edit_text(call.message,
            "<b>Gas deposit detected · Waiting for confirmations</b>\n\n"
            f"<b>Confirmed amount:</b> <code>{confirmed_amount} {symbol}</code>\n"
            f"<b>Still confirming:</b> <code>{pending_amount} {symbol}</code>\n"
            f"<b>Confirmations:</b> <code>{current}/{required}</code>\n\n"
            "Noyra will sweep the deposit only after the full balance reaches the required confirmations. "
            "No USD Gas has been credited yet.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:check:{intent_id}")],
                [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
            ]),
        )
    elif result.get("sweeping"):
        await _gas_edit_text(call.message,
            "<b>Gas deposit confirmed.</b>\n\n"
            "The Treasury sweep is still being processed. No USD Gas is credited until the sweep is verified.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:check:{intent_id}")],
                [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
            ]),
        )
    else:
        await _gas_edit_text(call.message,
            "<b>Gas deposit not detected yet.</b>\nWait a minute, then check again.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:check:{intent_id}")],
                [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
            ]),
        )



@router.callback_query(F.data == "gas:buy")
async def gas_buy_start(call: CallbackQuery):
    if await _gas_purchase_disabled_alert(call):
        return
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Gas purchases are available to user accounts.", show_alert=True)
        return
    telegram_id = int(call.from_user.id)
    _pending_gas_purchase_inputs[telegram_id] = {
        "step": "amount",
        "chat_id": int(call.message.chat.id),
        "message_id": int(call.message.message_id),
    }
    await _gas_edit_text(call.message,
        "<b>Buy Native Gas</b>\n\n"
        "Choose a USD amount, to proceed your Gas fee purchase.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="$1", callback_data="gas:amount_preset:1"),
                InlineKeyboardButton(style="success",  text="$2", callback_data="gas:amount_preset:2"),
            ],
            [InlineKeyboardButton(style="success",  text="Custom", callback_data="gas:amount_custom")],
            [
                InlineKeyboardButton(style="success",  text="$5", callback_data="gas:amount_preset:5"),
                InlineKeyboardButton(style="success",  text="$10", callback_data="gas:amount_preset:10"),
            ],
            [InlineKeyboardButton(style="success",  text="Back", callback_data="gas:buy_back")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "gas:amount_custom")
async def gas_buy_custom_amount(call: CallbackQuery):
    pending = _pending_gas_purchase_inputs.get(int(call.from_user.id))
    if not pending or pending.get("step") != "amount":
        await call.answer("Start a new Gas purchase first.", show_alert=True)
        return
    await _gas_edit_text(
        call.message,
        "<b>Custom Amount</b>\n\nEnter the USD amount of native gas you want to buy.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Back", callback_data="gas:buy")
        ]]),
    )
    await call.answer()


def _native_asset_picker_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="ETH", callback_data="gas:asset:ETH"),
         InlineKeyboardButton(style="success",  text="BNB", callback_data="gas:asset:BNB")],
        [InlineKeyboardButton(style="success",  text="Search", callback_data="gas:asset_search")],
        [InlineKeyboardButton(style="success",  text="SOL", callback_data="gas:asset:SOL"),
         InlineKeyboardButton(style="success",  text="TON", callback_data="gas:asset:TON")],
        [InlineKeyboardButton(style="success",  text="Back", callback_data="gas:buy")],
    ])


_NATIVE_GAS_NETWORK_CATALOG: dict[str, dict[str, Any]] = {
    "ETH": {"name": "Ethereum", "asset": "ETH", "aliases": ("ethereum", "mainnet", "sepolia"), "enabled": True},
    "BNB": {"name": "BNB Smart Chain", "asset": "BNB", "aliases": ("bsc", "binance", "bnb chain"), "enabled": True},
    "SOL": {"name": "Solana", "asset": "SOL", "aliases": ("sol", "solana devnet"), "enabled": True},
    "TON": {"name": "TON", "asset": "TON", "aliases": ("toncoin", "the open network"), "enabled": True},
    "OP": {"name": "Optimism", "asset": "ETH", "chain_id": 10, "aliases": ("optimism", "op mainnet"), "enabled": True},
    "BASE": {"name": "Base", "asset": "ETH", "chain_id": 8453, "aliases": ("base chain", "base mainnet"), "enabled": True},
    "ARB": {"name": "Arbitrum One", "asset": "ETH", "chain_id": 42161, "aliases": ("arbitrum", "arbitrum one"), "enabled": True},
    "POL": {"name": "Polygon PoS", "asset": "POL", "chain_id": 137, "aliases": ("polygon", "matic"), "enabled": True},
    "AVAX": {"name": "Avalanche C-Chain", "asset": "AVAX", "chain_id": 43114, "aliases": ("avalanche", "avax c chain"), "enabled": True},
    "CELO": {"name": "Celo", "asset": "CELO", "chain_id": 42220, "aliases": ("celo mainnet",), "enabled": True},
    "GNO": {"name": "Gnosis", "asset": "XDAI", "chain_id": 100, "aliases": ("gnosis chain", "xdai"), "enabled": True},
    "MNT": {"name": "Mantle", "asset": "MNT", "chain_id": 5000, "aliases": ("mantle network",), "enabled": True},
    "LINEA": {"name": "Linea", "asset": "ETH", "chain_id": 59144, "aliases": ("linea mainnet",), "enabled": True},
    "ZKSYNC": {"name": "zkSync Era", "asset": "ETH", "chain_id": 324, "aliases": ("zksync", "zk sync"), "enabled": True},
    "SCROLL": {"name": "Scroll", "asset": "ETH", "chain_id": 534352, "aliases": ("scroll mainnet",), "enabled": True},
    "MODE": {"name": "Mode", "asset": "ETH", "chain_id": 34443, "aliases": ("mode network",), "enabled": True},
    "BLAST": {"name": "Blast", "asset": "ETH", "chain_id": 81457, "aliases": ("blast mainnet",), "enabled": True},
    "SONIC": {"name": "Sonic", "asset": "S", "chain_id": 146, "aliases": ("sonic chain",), "enabled": True},
    "SEI": {"name": "Sei", "asset": "SEI", "chain_id": 1329, "aliases": ("sei network",), "enabled": True},
    "OPBNB": {"name": "opBNB", "asset": "BNB", "chain_id": 204, "aliases": ("opbnb network",), "enabled": True},
    "CRONOS": {"name": "Cronos", "asset": "CRO", "chain_id": 25, "aliases": ("cronos chain",), "enabled": True},
    "BERACHAIN": {"name": "Berachain", "asset": "BERA", "chain_id": 80094, "aliases": ("bera",), "enabled": True},
    "MONAD": {"name": "Monad", "asset": "MON", "chain_id": 143, "aliases": ("monad chain",), "enabled": True},
    "HYPEREVM": {"name": "HyperEVM", "asset": "HYPE", "chain_id": 999, "aliases": ("hyper evm",), "enabled": True},
    "SUI": {"name": "Sui", "asset": "SUI", "aliases": ("sui network",), "enabled": False},
    "APTOS": {"name": "Aptos", "asset": "APT", "aliases": ("aptos network",), "enabled": True},
    "INJ": {"name": "Injective", "asset": "INJ", "aliases": ("injective",), "enabled": False},
    "NEAR": {"name": "NEAR Protocol", "asset": "NEAR", "aliases": ("near protocol",), "enabled": True},
    "TRX": {"name": "TRON", "asset": "TRX", "aliases": ("tron",), "enabled": True},
    "ADA": {"name": "Cardano", "asset": "ADA", "aliases": ("cardano",), "enabled": False},
    "DOT": {"name": "Polkadot", "asset": "DOT", "aliases": ("polkadot",), "enabled": False},
    "ATOM": {"name": "Cosmos Hub", "asset": "ATOM", "aliases": ("cosmos", "cosmos hub"), "enabled": False},
}


def _native_asset_search_keyboard(network_ids: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for network_id in network_ids:
        network = _NATIVE_GAS_NETWORK_CATALOG[network_id]
        status = "" if network["enabled"] else " · Coming soon"
        label = f"{network['name']} · {network['asset']}{status}"
        rows.append([InlineKeyboardButton(style="success", 
            text=label[:64],
            callback_data=f"gas:asset:{network_id}",
        )])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:asset_picker")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _find_native_asset_matches(query: str) -> list[str]:
    raw = str(query or "").strip().casefold()
    if not raw:
        return []
    exact_aliases = {
        alias.casefold(): network_id
        for network_id, network in _NATIVE_GAS_NETWORK_CATALOG.items()
        for alias in (network_id, network["name"], *network["aliases"])
    }
    exact = exact_aliases.get(raw)
    if exact:
        return [exact]
    return [
        network_id
        for network_id, network in _NATIVE_GAS_NETWORK_CATALOG.items()
        if any(raw in str(value).casefold() for value in (
            network_id, network["name"], network["asset"], *network["aliases"]
        ))
    ]

async def _show_native_asset_picker(message, usd_amount: Decimal) -> None:
    await _gas_edit_text(
        message,
        "<b>Choose Native Asset</b>\n\n"
        f"<b>USD value:</b> <code>${usd_amount:,.2f}</code>\n"
        "Choose the Gas token you want to buy.",
        parse_mode=ParseMode.HTML,
        reply_markup=_native_asset_picker_keyboard(),
    )


@router.callback_query(F.data.startswith("gas:amount_preset:"))
async def gas_buy_amount_preset(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    pending = _pending_gas_purchase_inputs.get(telegram_id)
    if not pending or pending.get("step") != "amount":
        await call.answer("Start a new Gas purchase first.", show_alert=True)
        return
    try:
        usd_amount = normalize_usd(call.data.rsplit(":", 1)[-1])
    except (GasError, InvalidOperation, ValueError):
        await call.answer("Invalid amount.", show_alert=True)
        return
    pending["usd_amount"] = format(usd_amount, "f")
    pending["step"] = "asset"
    await _show_native_asset_picker(call.message, usd_amount)
    await call.answer()


@router.callback_query(F.data == "gas:buy_back")
async def gas_buy_back(call: CallbackQuery):
    _pending_gas_purchase_inputs.pop(int(call.from_user.id), None)
    await gas_open(call)


@router.callback_query(F.data == "gas:buy_cancel")
async def gas_buy_cancel(call: CallbackQuery):
    _pending_gas_purchase_inputs.pop(int(call.from_user.id), None)
    await _gas_edit_text(call.message,
        "<b>Gas purchase cancelled.</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "gas:asset_search")
async def gas_native_asset_search_start(call: CallbackQuery):
    pending = _pending_gas_purchase_inputs.get(int(call.from_user.id))
    if not pending or pending.get("step") != "asset":
        await call.answer("Start a new Gas purchase first.", show_alert=True)
        return
    pending["step"] = "network_search"
    await _gas_edit_text(
        call.message,
        "<b>Search Network</b>\n\nSearch by network name, short name or native token, e.g. Base, BASE, Arbitrum, ETH or POL.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:asset_picker"),
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="gas:buy_cancel"),
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "gas:asset_picker")
async def gas_native_asset_picker_back(call: CallbackQuery):
    pending = _pending_gas_purchase_inputs.get(int(call.from_user.id))
    if not pending or pending.get("step") not in {"asset", "network_search"}:
        await call.answer("Start a new Gas purchase first.", show_alert=True)
        return
    pending["step"] = "asset"
    await _show_native_asset_picker(call.message, normalize_usd(pending.get("usd_amount", "0")))
    await call.answer()


@router.callback_query(F.data.startswith("gas:asset:"))
async def gas_buy_choose_asset(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    pending = _pending_gas_purchase_inputs.get(telegram_id)
    if not pending or pending.get("step") != "asset":
        await call.answer("Start a new Gas purchase first.", show_alert=True)
        return
    network_id = call.data.rsplit(":", 1)[-1].upper()
    network_choice = _NATIVE_GAS_NETWORK_CATALOG.get(network_id)
    if not network_choice or not network_choice.get("enabled"):
        label = network_choice["name"] if network_choice else "This network"
        await call.answer(f"{label} native purchases are coming soon.", show_alert=True)
        return
    asset = str(network_choice["asset"]).upper()
    if asset not in supported_native_assets():
        await call.answer(f"{network_choice['name']} native purchases are not enabled yet.", show_alert=True)
        return
    chain_id = network_choice.get("chain_id")
    testnet_mode = bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
    testnet_networks = {
        "SEI": (1328, "Sei Testnet"),
        "OPBNB": (5611, "opBNB Testnet"),
        "CRONOS": (338, "Cronos Testnet"),
        "BERACHAIN": (80069, "Berachain Bepolia"),
        "MONAD": (10143, "Monad Testnet"),
        "HYPEREVM": (998, "HyperEVM Testnet"),
        "ZKSYNC": (312, "zkSync Era Testnet"),
    }
    if testnet_mode and network_id in testnet_networks:
        chain_id, network_label = testnet_networks[network_id]
    elif chain_id is None and testnet_mode and asset == "ETH":
        network_label = "Ethereum Sepolia"
    elif chain_id is None and testnet_mode and asset == "BNB":
        network_label = "BNB Smart Chain Testnet"
    elif chain_id is None and testnet_mode and asset == "SOL":
        network_label = "Solana Devnet"
    elif chain_id is None and testnet_mode and asset == "TON":
        network_label = "TON Testnet"
    elif chain_id is None and testnet_mode and asset == "NEAR":
        network_label = "NEAR Testnet"
    elif chain_id is None and asset == "NEAR":
        network_label = "NEAR Mainnet"
    else:
        network_label = str(network_choice["name"])
    pending["asset"] = asset
    pending["network_id"] = network_id
    pending["chain_id"] = int(chain_id) if chain_id is not None else None
    pending["network_label"] = network_label
    pending["step"] = "address"
    await _gas_edit_text(call.message,
        f"<b>Buy {asset} · {network_label}</b>\n\n"
        f"Enter the destination wallet address to receive your {asset}.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="gas:buy_cancel")
        ]]),
    )
    await call.answer()


async def _native_gas_quote_text(quote_row: dict) -> str:
    asset = str(quote_row["asset"])
    network = str(quote_row["network"])
    return (
        f"<b>Confirm {html.escape(asset)} Gas</b>\n\n"
        f"<b>Network:</b> <code>{html.escape(network)}</code>\n\n"
        f"<b>To:</b> <code>{html.escape(str(quote_row['destination_address']))}</code>\n\n"
        f"<b>Receive:</b> <code>{format_native_amount(quote_row['native_amount'])} {html.escape(asset)}</code>\n\n"
        f"<b>Fees:</b> <code>${Decimal(str(quote_row['service_fee_usd'])):,.2f} + "
        f"{format_native_amount(quote_row['native_network_fee'])} {html.escape(asset)}</code>\n\n"
        f"<b>Total:</b> <code>${Decimal(str(quote_row['total_debit_usd'])):,.2f}</code>\n\n"
        "<i>Expires in 60s. No debit until confirmed.</i>"
    )


async def _refresh_native_gas_quote_once(telegram_id: int, quote_row: dict) -> dict | None:
    """Fetch a fresh market/network quote and update the same live quote row."""
    asset = str(quote_row["asset"])
    destination = str(quote_row["destination_address"])
    usd_amount = Decimal(str(quote_row["requested_usd"]))
    market_price = await gas_price_service.get_market_price_usd(asset)
    base_quote = calculate_gas_quote(asset, usd_amount, market_price)
    estimate = await native_gas_adapter.estimate_transfer(
        asset, destination, base_quote.native_amount, market_price,
        chain_id=int(quote_row["chain_id"]) if quote_row.get("chain_id") is not None else None,
    )
    refreshed = calculate_gas_quote(
        asset, usd_amount, market_price,
        network_fee_usd=estimate.network_fee_usd,
        network_fee_native=estimate.network_fee_native,
        network=estimate.network,
    )
    return await gas_service.refresh_purchase_quote(
        telegram_id, str(quote_row["id"]), refreshed,
        chain_id=estimate.chain_id,
        gas_limit=estimate.gas_limit,
        max_fee_per_gas=estimate.max_fee_per_gas,
        wallet_address=estimate.wallet_address,
        explorer_url=estimate.explorer_url,
    )


async def _refresh_native_gas_quote_session(
    bot, telegram_id: int, quote_id: str, chat_id: int, message_id: int,
    session_id: str, deadline,
) -> None:
    """Refresh the same quote row and only edit its displayed values every 15 seconds."""
    try:
        while datetime.now(timezone.utc) < deadline:
            await asyncio.sleep(min(15.0, max(
                0.0, (deadline - datetime.now(timezone.utc)).total_seconds()
            )))
            if datetime.now(timezone.utc) >= deadline:
                break
            existing = await gas_service.get_purchase_quote(telegram_id, quote_id)
            if not existing or str(existing.get("status")) != "quoted":
                return
            try:
                updated = await _refresh_native_gas_quote_once(telegram_id, existing)
                if not updated:
                    return
                await _gas_bot_edit_message_text(
                    bot, await _native_gas_quote_text(updated),
                    chat_id=chat_id, message_id=message_id,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Confirm Purchase",
                            callback_data=f"gas:quote_confirm:{quote_id}",
                        ),
                        InlineKeyboardButton(style="success",  text="Cancel",
                            callback_data=f"gas:quote_cancel:{quote_id}",
                        ),
                    ]]),
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.warning(
                    "[GAS] Live quote refresh failed for session %s; retaining the last quote",
                    session_id, exc_info=True,
                )
                continue
    except asyncio.CancelledError:
        raise
    finally:
        if datetime.now(timezone.utc) >= deadline:
            try:
                expired = await gas_service.expire_purchase_quote_session(telegram_id, session_id)
                if expired:
                    await _gas_bot_edit_message_text(
                        bot,
                        "<b>Gas quote expired</b>\n\n"
                        "This 15-minute quote session has ended. Start a new purchase to get a fresh quote.",
                        chat_id=chat_id, message_id=message_id,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
                        ]]),
                    )
            except Exception:
                logger.info("[GAS] Could not finalize quote session %s", session_id, exc_info=True)


async def restore_native_gas_quote_sessions(bot) -> int:
    """Resume durable live quote refreshes after a bot process restart."""
    rows = await gas_service.list_active_quote_messages()
    restored = 0
    for row in rows:
        try:
            asyncio.create_task(
                _refresh_native_gas_quote_session(
                    bot,
                    int(row["telegram_id"]),
                    str(row["id"]),
                    int(row["telegram_chat_id"]),
                    int(row["telegram_message_id"]),
                    str(row["session_id"]),
                    row["session_expires_at"],
                ),
                name=f"noyra-gas-quote-refresh-{str(row['id'])[:8]}",
            )
            restored += 1
        except Exception:
            logger.exception(
                "[GAS] Could not restore quote refresh task for quote %s",
                row.get("id"),
            )
    if restored:
        logger.info("[GAS] Restored %s active native Gas quote refresh session(s)", restored)
    return restored


@router.callback_query(F.data.startswith("gas:quote_cancel:"))
async def gas_purchase_quote_cancel(call: CallbackQuery):
    quote_id = call.data.rsplit(":", 1)[-1]
    cancelled = await gas_service.cancel_purchase_quote(call.from_user.id, quote_id)
    if not cancelled:
        quote = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
        if quote and str(quote.get("status")) in {"reserved", "broadcast", "completed"}:
            await call.answer("This purchase is already processing and cannot be cancelled safely.", show_alert=True)
            return
        await call.answer("This quote is no longer active.", show_alert=True)
        return
    await _gas_edit_text(call.message,
        "<b>Gas quote cancelled.</b>\n\nNo balance was reserved or deducted.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
        ]]),
    )
    await call.answer("Quote cancelled.")


@router.callback_query(F.data.startswith("gas:quote_confirm:"))
async def gas_purchase_quote_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This quote belongs to a user account.", show_alert=True)
        return
    quote_id = call.data.rsplit(":", 1)[-1]
    current_quote = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
    if not current_quote:
        await call.answer("Gas quote not found.", show_alert=True)
        return
    session_deadline = current_quote.get("session_expires_at") or current_quote.get("expires_at")
    if (
        str(current_quote.get("status")) in {"quoted", "expired"}
        and session_deadline <= datetime.now(timezone.utc)
    ):
        session_id = current_quote.get("session_id")
        if session_id:
            await gas_service.expire_purchase_quote_session(call.from_user.id, str(session_id))
        await _gas_edit_text(
            call.message,
            "<b>Gas quote expired</b>\n\n"
            "This 15-minute quote session has ended. Start a new purchase to get a fresh quote.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
        )
        await call.answer("Quote session expired.", show_alert=True)
        return
    is_super_admin = await role_for(call.from_user.id) == "super_admin"
    if (
        not bool(get_settings().GAS_NATIVE_PURCHASES_ENABLED)
        and (not is_super_admin or not bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY))
        and str(current_quote.get("status")) in {"quoted", "reserved"}
    ):
        if str(current_quote.get("status")) == "quoted":
            await gas_service.cancel_purchase_quote(call.from_user.id, quote_id)
        elif not current_quote.get("tx_hash"):
            try:
                await gas_service.refund_purchase(
                    call.from_user.id, quote_id, "Native Gas purchases were disabled before broadcast.",
                    confirmed_failure=True,
                )
            except Exception:
                logger.exception("[GAS] Could not release disabled purchase reservation %s", quote_id)
        await _gas_edit_text(call.message,
            "<b>Native Gas purchases are disabled.</b>\n\n"
            "The quote was cancelled and any unbroadcast reservation was released.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
            ]]),
        )
        await call.answer()
        return
    try:
        reserved = await gas_service.reserve_purchase(call.from_user.id, quote_id)
    except GasError as exc:
        if (
            "insufficient usd gas balance" in str(exc).lower()
            and not bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
        ):
            checkout = None
            try:
                await gas_service.begin_native_payment(call.from_user.id, quote_id)
                checkout = await paystack_service.create_native_gas_checkout(
                    call.from_user.id, quote_id, Decimal(str(current_quote["total_debit_usd"]))
                )
                await gas_service.attach_native_payment_reference(quote_id, checkout["reference"])
                amount_ngn = int(checkout["amount_ngn"])
                payment_text = (
                    "<b>Native Gas · Naira Pay</b>\n\n"
                    f"<code>{format_native_amount(current_quote['native_amount'])} {html.escape(str(current_quote['asset']))}</code> · <i>Deliver amount</i>\n"
                    f"<b>Network:</b> <code>{html.escape(str(current_quote['network']))}</code>\n"
                    f"<b>Total to pay:</b> <code>₦{amount_ngn:,}</code>\n\n"
                    f"Pay securely with Paystack. Your {html.escape(str(current_quote['asset']))} will be sent automatically after payment is confirmed."
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(style="success",  text="Complete Payment", url=checkout["authorization_url"])]
                    if checkout.get("checkout_type") == "hosted" else
                    [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")]
                ])
                if checkout.get("checkout_type") != "hosted":
                    payment_text += (
                        f"\n\n<b>Bank:</b> <code>{html.escape(str(checkout['bank_name']))}</code>"
                        f"\n<b>Name:</b> <code>{html.escape(str(checkout['account_name']))}</code>"
                        f"\n<b>Account:</b> <code>{html.escape(str(checkout['account_number']))}</code>"
                        f"\n\n<code>Transfer the exact amount. Delivery starts after verification.</code>"
                    )
                await _gas_edit_text(
                    call.message, payment_text, parse_mode=ParseMode.HTML,
                    reply_markup=keyboard, disable_web_page_preview=True,
                )
                await paystack_service.attach_checkout_message(
                    checkout["reference"], call.message.chat.id, call.message.message_id
                )
                await call.answer()
            except (GasError, PaystackError, ValueError) as payment_exc:
                if checkout is None:
                    try:
                        await gas_service.release_uninitialized_native_payment(call.from_user.id, quote_id)
                    except Exception:
                        logger.exception("[GAS] Could not restore uninitialized Naira quote %s", quote_id)
                logger.exception("[GAS] Could not create native Gas Naira checkout for quote %s", quote_id)
                await call.answer(str(payment_exc)[:180], show_alert=True)
            return
        if "expired" in str(exc).lower() and str(current_quote.get("status")) == "quoted":
            session_deadline = current_quote.get("session_expires_at") or current_quote.get("expires_at")
            if session_deadline <= datetime.now(timezone.utc):
                session_id = current_quote.get("session_id")
                if session_id:
                    await gas_service.expire_purchase_quote_session(call.from_user.id, str(session_id))
                else:
                    await gas_service.cancel_purchase_quote(call.from_user.id, quote_id)
                await _gas_edit_text(
                    call.message,
                    "<b>Gas quote expired</b>\n\n"
                    "This 15-minute quote session has ended. Start a new purchase to get a fresh quote.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                        InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
                    ]]),
                )
                await call.answer("Quote session expired.", show_alert=True)
                return
            try:
                # Background refresh remains primary; this is only the stale-quote fallback.
                refreshed = await _refresh_native_gas_quote_once(
                    call.from_user.id, current_quote
                )
                if not refreshed:
                    # The background task may have refreshed the row first.
                    refreshed = await gas_service.get_purchase_quote(
                        call.from_user.id, quote_id
                    )
                now = datetime.now(timezone.utc)
                if (
                    not refreshed
                    or str(refreshed.get("status")) != "quoted"
                    or refreshed["expires_at"] <= now
                    or (refreshed.get("session_expires_at") or refreshed["expires_at"]) <= now
                ):
                    raise GasError("A fresh quote is not available yet.")
                await _gas_edit_text(
                    call.message,
                    await _native_gas_quote_text(refreshed),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Confirm Purchase",
                            callback_data=f"gas:quote_confirm:{quote_id}",
                        ),
                        InlineKeyboardButton(style="success",  text="Cancel",
                            callback_data=f"gas:quote_cancel:{quote_id}",
                        ),
                    ]]),
                    disable_web_page_preview=True,
                )
            except Exception:
                logger.warning(
                    "[GAS] Immediate quote refresh failed for quote %s",
                    quote_id, exc_info=True,
                )
                await call.answer(
                    "Couldn't refresh this quote. Please try Confirm again.",
                    show_alert=True,
                )
                return
            await call.answer("Quote refreshed. Please confirm the updated quote.")
            return
        else:
            await call.answer(str(exc), show_alert=True)
            await _gas_edit_text(
                call.message,
                f"<b>Gas quote unavailable.</b>\n\n{html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                ]]),
            )
            return
    if str(reserved.get("status")) == "completed":
        balance = await gas_service.get_balance(call.from_user.id)
        await _gas_edit_text(call.message,
            _gas_purchase_complete_message(reserved, balance),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
            disable_web_page_preview=True,
        )
        await _notify_gas_purchase_buyer(call.bot, reserved)
        await _notify_gas_purchase_admins(call.bot, reserved)
        await call.answer()
        return

    if str(reserved.get("status")) == "broadcast":
        await _gas_edit_text(call.message,
            "<b>Gas transaction is already being processed.</b>\n\n"
            "Noyra has saved the transaction hash. Check its network status below; no second transfer will be created.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Check Transaction", callback_data=f"gas:purchase_check:{quote_id}"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
        )
        await call.answer()
        return

    asset = str(reserved["asset"])
    destination = str(reserved["destination_address"])
    estimate = NativeTransferEstimate(
        asset=asset,
        network=str(reserved["network"]),
        chain_id=int(reserved["chain_id"]),
        explorer_url=str(reserved.get("explorer_url") or ""),
        wallet_address=str(reserved.get("wallet_address") or ""),
        destination_address=destination,
        gas_limit=int(reserved["gas_limit"]),
        max_fee_per_gas=int(reserved["max_fee_per_gas"]),
        network_fee_native=Decimal(str(reserved["native_network_fee"])),
        network_fee_usd=Decimal(str(reserved["network_fee_usd"])),
    )
    await call.answer("Confirming and sending native Gas…")
    await _gas_edit_text(call.message,
        "<b>Gas purchase processing.</b>\n\n"
        "Your USD Gas has been reserved. Noyra is submitting and verifying the native transfer.",
        parse_mode=ParseMode.HTML,
    )
    try:
        if (
            not bool(get_settings().GAS_NATIVE_PURCHASES_ENABLED)
            and (
                await role_for(call.from_user.id) != "super_admin"
                or not bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
            )
        ):
            balance = await gas_service.refund_purchase(
                call.from_user.id, quote_id,
                "Native Gas purchases were disabled before transaction broadcast.",
                confirmed_failure=True,
            )
            await _gas_edit_text(call.message,
                "<b>Native Gas purchases were disabled.</b>\n\n"
                f"Your reservation was refunded. Available balance: <code>${balance:,.2f} USD</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                ]]),
            )
            return

        async def persist_before_broadcast(tx_hash: str, encrypted_signed_tx: str) -> None:
            await gas_service.mark_purchase_broadcast(
                call.from_user.id, quote_id, tx_hash, encrypted_signed_tx
            )

        result = await native_gas_adapter.broadcast_transfer(
            asset, destination, Decimal(str(reserved["native_amount"])), estimate,
            persist_before_broadcast=persist_before_broadcast,
        )
        completed = await gas_service.complete_purchase(call.from_user.id, quote_id, result.tx_hash, result.network_fee_native)
        await _notify_gas_purchase_buyer(call.bot, completed, message=call.message)
        await _notify_gas_purchase_admins(call.bot, completed)
    except GasNetworkError as exc:
        current = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
        safe_to_refund = bool(
            current and (
                str(current.get("status")) == "reserved" and not current.get("tx_hash")
                or exc.definitive_failure
            )
        )
        if safe_to_refund:
            try:
                balance = await gas_service.refund_purchase(
                    call.from_user.id, quote_id, str(exc), confirmed_failure=True,
                    actual_network_fee_native=exc.actual_network_fee_native,
                )
                await _gas_edit_text(call.message,
                    "<b>Gas purchase failed and was refunded.</b>\n\n"
                    f"{html.escape(str(exc))}\n"
                    + (f"<b>Network fee paid:</b> <code>{format_native_amount(exc.actual_network_fee_native)} {html.escape(str(current.get('asset') or 'native'))}</code>\n" if exc.actual_network_fee_native > 0 else "")
                    + f"<b>Available Gas balance:</b> <code>${balance:,.2f} USD</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                    ]]),
                )
            except Exception:
                logger.exception("[GAS] Refund reconciliation failed for quote %s", quote_id)
                await _gas_edit_text(call.message,
                    "<b>Gas purchase needs support review.</b>\n\nThe transaction was not marked successful and the reservation remains protected.",
                    parse_mode=ParseMode.HTML,
                )
        else:
            await gas_service.release_purchase_reconciliation_claim(call.from_user.id, quote_id)
            await _gas_edit_text(call.message,
                "<b>Gas transaction is still being reconciled.</b>\n\n"
                f"{html.escape(str(exc))}\n"
                "Your reserved balance will not be released until Noyra confirms the transaction outcome.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                ]]),
            )
    except Exception:
        logger.exception("[GAS] Purchase orchestration failed for quote %s", quote_id)
        current = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
        if current and str(current.get("status")) == "reserved" and not current.get("tx_hash"):
            try:
                balance = await gas_service.refund_purchase(
                    call.from_user.id, quote_id, "Purchase could not be started.", confirmed_failure=True
                )
                await _gas_edit_text(call.message,
                    "<b>Gas purchase could not be started.</b>\n\n"
                    f"Your reservation was refunded. Balance: <code>${balance:,.2f} USD</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.exception("[GAS] Pre-broadcast refund failed for quote %s", quote_id)
                await _gas_edit_text(call.message,
                    "<b>Gas purchase needs support review.</b>\nYour reserved balance remains protected.",
                    parse_mode=ParseMode.HTML,
                )
        else:
            await _gas_edit_text(call.message,
                "<b>Gas purchase is awaiting transaction reconciliation.</b>\n"
                "Your reservation remains protected while the transaction outcome is checked.",
                parse_mode=ParseMode.HTML,
            )



@router.callback_query(F.data.startswith("gas:purchase_check:"))
async def gas_purchase_check(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("This Gas purchase belongs to a user account.", show_alert=True)
        return
    quote_id = call.data.rsplit(":", 1)[-1]
    quote = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
    if not quote:
        await call.answer("Gas purchase not found.", show_alert=True)
        return
    status = str(quote.get("status") or "")
    if status == "completed":
        balance = await gas_service.get_balance(call.from_user.id)
        tx_hash = str(quote.get("tx_hash") or "")
        explorer = str(quote.get("explorer_url") or "").rstrip("/")
        tx_link = f'<a href="{html.escape(_gas_transaction_url(quote, tx_hash), quote=True)}">Open Transaction</a>' if tx_hash else "Transaction confirmed"
        await _gas_edit_text(call.message,
            "<b>Gas Purchase Complete</b>\n\n"
            f"<b>Delivered:</b> <code>{html.escape(format_native_amount(quote['native_amount']))} {html.escape(str(quote['asset']))}</code>\n"
            f"<b>Available balance:</b> <code>${balance:,.2f} USD</code>\n"
            f"{tx_link}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
            disable_web_page_preview=True,
        )
        await _notify_gas_purchase_buyer(call.bot, quote)
        await _notify_gas_purchase_admins(call.bot, quote)
        await call.answer()
        return
    if status == "reserved" and not quote.get("tx_hash"):
        await _gas_edit_text(call.message,
            "<b>Gas purchase reservation is ready.</b>\n\n"
            "No transaction hash has been recorded yet. You can safely retry the same purchase.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Continue Purchase", callback_data=f"gas:quote_confirm:{quote_id}"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
        )
        await call.answer()
        return
    if status != "broadcast" or not quote.get("tx_hash") or not quote.get("encrypted_signed_tx"):
        await call.answer("This purchase is not awaiting a transaction check.", show_alert=True)
        return
    claimed = await gas_service.claim_purchase_for_reconciliation(call.from_user.id, quote_id)
    if not claimed:
        await call.answer("This transaction is already being checked. Try again shortly.", show_alert=True)
        return
    quote = claimed

    estimate = NativeTransferEstimate(
        asset=str(quote["asset"]),
        network=str(quote["network"]),
        chain_id=int(quote["chain_id"]),
        explorer_url=str(quote.get("explorer_url") or ""),
        wallet_address=str(quote.get("wallet_address") or ""),
        destination_address=str(quote["destination_address"]),
        gas_limit=int(quote["gas_limit"]),
        max_fee_per_gas=int(quote["max_fee_per_gas"]),
        network_fee_native=Decimal(str(quote["native_network_fee"])),
        network_fee_usd=Decimal(str(quote["network_fee_usd"])),
    )
    await call.answer("Checking saved transaction…")
    try:
        result = await native_gas_adapter.reconcile_saved_transfer(
            str(quote["asset"]), str(quote["destination_address"]),
            Decimal(str(quote["native_amount"])), str(quote["tx_hash"]),
            str(quote["encrypted_signed_tx"]), estimate,
        )
        if result is None:
            await gas_service.release_purchase_reconciliation_claim(call.from_user.id, quote_id)
            explorer = str(quote.get("explorer_url") or "").rstrip("/")
            tx_url = f"{explorer}/tx/{quote['tx_hash']}" if explorer else ""
            await _gas_edit_text(call.message,
                "<b>Gas transaction is still pending.</b>\n\n"
                "The saved transaction has not received a confirmed receipt. Your reservation remains protected.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:purchase_check:{quote_id}")],
                    [InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")],
                ]),
                disable_web_page_preview=True,
            )
            return
        completed = await gas_service.complete_purchase(
            call.from_user.id, quote_id, result.tx_hash, result.network_fee_native
        )
        balance = await gas_service.get_balance(call.from_user.id)
        tx_url = _gas_transaction_url(completed, result.tx_hash)
        await _gas_edit_text(call.message,
            "<b>Gas Purchase Complete</b>\n\n"
            f"<b>Delivered:</b> <code>{html.escape(format_native_amount(completed['native_amount']))} {html.escape(str(completed['asset']))}</code>\n"
            f"<b>Actual network fee:</b> <code>{format_native_amount(result.network_fee_native)} {html.escape(str(completed['asset']))}</code>\n"
            f"<b>Total debited:</b> <code>${Decimal(str(completed.get('actual_total_debit_usd') or completed['total_debit_usd'])):,.2f} USD</code>\n"
            f"<b>Available Gas balance:</b> <code>${balance:,.2f} USD</code>\n\n"
            f'<a href="{html.escape(tx_url, quote=True)}">Open Transaction</a>',
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
            ]]),
            disable_web_page_preview=True,
        )
        await _notify_gas_purchase_buyer(call.bot, completed)
        await _notify_gas_purchase_admins(call.bot, completed)
    except GasNetworkError as exc:
        current = await gas_service.get_purchase_quote(call.from_user.id, quote_id)
        if exc.definitive_failure:
            try:
                balance = await gas_service.refund_purchase(
                    call.from_user.id, quote_id, str(exc), confirmed_failure=True,
                    actual_network_fee_native=exc.actual_network_fee_native,
                )
                await _gas_edit_text(call.message,
                    "<b>Gas transaction failed and was refunded.</b>\n\n"
                    f"{html.escape(str(exc))}\n"
                    + (f"<b>Network fee paid:</b> <code>{format_native_amount(exc.actual_network_fee_native)} {html.escape(str(current.get('asset') or 'native'))}</code>\n" if exc.actual_network_fee_native > 0 else "")
                    + f"<b>Available Gas balance:</b> <code>${balance:,.2f} USD</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                    ]]),
                )
            except Exception:
                logger.exception("[GAS] Failed transaction refund reconciliation failed for quote %s", quote_id)
                await _gas_edit_text(call.message,
                    "<b>Gas purchase requires support review.</b>\nThe reserved balance remains protected.",
                    parse_mode=ParseMode.HTML,
                )
        else:
            await gas_service.release_purchase_reconciliation_claim(call.from_user.id, quote_id)
            await _gas_edit_text(call.message,
                "<b>Gas transaction is still being reconciled.</b>\n\n"
                f"{html.escape(str(exc))}\n"
                "The reservation remains protected.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="Check Again", callback_data=f"gas:purchase_check:{quote_id}"),
                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open"),
                ]]),
            )


@router.callback_query(F.data == "gas:buyers")
async def gas_admin_buyers(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    rows = await gas_service.list_recent_purchases(25)
    if not rows:
        body = "<b>Gas Buyers</b>\n\nNo native Gas purchases have been recorded yet."
    else:
        lines = ["<b>Recent Gas Purchases</b>"]
        for row in rows:
            status = str(row["status"]).upper()
            tx_hash = str(row.get("tx_hash") or "")
            explorer = str(row.get("explorer_url") or "").rstrip("/")
            tx_link = f' · <a href="{html.escape(explorer + "/tx/" + tx_hash, quote=True)}">Open Tx</a>' if tx_hash and explorer else ""
            lines.append(
                f"\n<code>{str(row['id'])[:8].upper()}</code> · <b>{html.escape(str(row['asset']))}</b>"
                f"\nUser: <code>{int(row['telegram_id'])}</code>"
                f"\nNetwork: {html.escape(str(row['network']))}"
                f"\nDelivered: <code>{html.escape(format_native_amount(row['native_amount']))} {html.escape(str(row['asset']))}</code>"
                f"\nDebit: <code>${Decimal(str(row['final_debit_usd'])):,.2f}</code> · {html.escape(status)}{tx_link}"
            )
        body = "\n".join(lines)
    await _gas_edit_text(call.message,
        body, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Refresh", callback_data="gas:buyers"),
            InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        ]]),
    )
    await call.answer()







@router.message(Command("help"))
async def user_help_command(message: Message):
    if not message.from_user or await role_for(message.from_user.id) not in {"user", "admin", "super_admin"}:
        return
    await message.answer(
        "<b>How to Use Noyra AI</b>\n\n"
        "Use your dashboard to access reply generation, credits, plans and Gas. "
        "For assistance, contact Support or open the Help guide below.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Support", callback_data="user_support:start"),
                InlineKeyboardButton(style="success",  text="Help", callback_data="user_help:faq"),
            ],
            [InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open")],
        ]),
    )


@router.callback_query(F.data == "user_help:open")
async def user_help_open(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<b>How to Use Noyra AI</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Support", callback_data="user_support:start"),
                InlineKeyboardButton(style="success",  text="Help", callback_data="user_help:faq"),
            ],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "user_support:start")
async def user_support_start(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use support.", show_alert=True)
        return
    _pending_support_tickets.add(call.from_user.id)
    await call.message.edit_text(
        "<b>Contact Noyra Support</b>\n\n"
        "Describe the issue you're experiencing. Include what happened and "
        "any relevant details. Our team will respond here in Telegram.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="Cancel", callback_data="user_support:cancel")
        ]]),
    )
    await call.answer()


@router.callback_query(F.data == "user_support:cancel")
async def user_support_cancel(call: CallbackQuery):
    _pending_support_tickets.discard(call.from_user.id)
    await user_help_open(call)


def _support_ticket_text(ticket: dict) -> str:
    code = html.escape(str(ticket.get("ticket_code") or ""))
    name = html.escape(str(ticket.get("display_name") or "Unknown"))
    username = f"@{html.escape(str(ticket['username']))}" if ticket.get("username") else "not set"
    status = "Awaiting response" if ticket.get("status") == "open" else (
        "Replied · still open" if ticket.get("status") == "replied" else "Closed"
    )
    body = (
        f"<b>Support Ticket {code}</b>\n"
        f"Status: {html.escape(status)}\n"
        f"User: {name}\nUsername: {username}\n"
        f"Telegram ID: <code>{int(ticket['telegram_id'])}</code>\n\n"
        f"<b>Issue</b>\n{html.escape(str(ticket.get('issue') or ''))}"
    )
    if ticket.get("close_reason"):
        body += f"\n\n<b>Closure reason</b>\n{html.escape(str(ticket['close_reason']))}"
    return body


def _support_ticket_markup(ticket: dict) -> InlineKeyboardMarkup:
    code = html.escape(str(ticket.get("ticket_code") or ""))
    rows = []
    if ticket.get("status") != "closed":
        rows.extend([
            [
                InlineKeyboardButton(style="success",  text="Reply Ticket", callback_data=f"support:reply:{code}"),
                InlineKeyboardButton(style="success",  text="Auto Fix", callback_data=f"support:autofix:{code}"),
            ],
            [InlineKeyboardButton(style="success",  text="Close Ticket", callback_data=f"support:close:{code}")],
        ])
    rows.append([InlineKeyboardButton(style="success",  text="← Back to Inbox", callback_data="support:page:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_support_inbox(message: Message, *, page: int = 0, edit: bool = False) -> None:
    page_size = 10
    tickets, total = await repository.list_active_support_tickets(
        limit=page_size, offset=max(0, page) * page_size
    )
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    if not tickets and page > 0:
        await _render_support_inbox(message, page=total_pages - 1, edit=edit)
        return

    lines = [
        "<b>Noyra Support Inbox</b>",
        f"Active tickets: {total} · Page {page + 1}/{total_pages}",
        "",
    ]
    if tickets:
        lines.extend(
            f"• <code>{html.escape(str(ticket.get('ticket_code') or ''))}</code>"
            for ticket in tickets
        )
        lines.extend(["", "Long-press a ticket ID to copy it, then choose Open Ticket."])
    else:
        lines.append("No active support tickets right now.")

    rows = [[
        InlineKeyboardButton(style="success",  text="Open Ticket", callback_data=f"support:open_prompt:{page}"),
        InlineKeyboardButton(style="success",  text="Refresh", callback_data=f"support:page:{page}"),
    ]]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(style="success",  text="← Previous", callback_data=f"support:page:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(InlineKeyboardButton(style="success",  text="Next →", callback_data=f"support:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    body = "\n".join(lines)
    if edit:
        await message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await message.answer(body, parse_mode=ParseMode.HTML, reply_markup=markup)


@router.message(Command("support"))
async def support_command(message: Message):
    role = await role_for(message.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await message.answer("Your account cannot use Support.")
        return
    if role == "super_admin":
        await _render_support_inbox(message)
        return
    _pending_support_tickets.add(message.from_user.id)
    await message.answer(
        "<b>Contact Noyra Support</b>\n\n"
        "Describe the issue you're experiencing. Include what happened and "
        "any relevant details. Our team will respond here in Telegram.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("support:page:"))
async def support_inbox_page(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can manage support tickets.", show_alert=True)
        return
    _pending_support_open.pop(call.from_user.id, None)
    _pending_support_closes.pop(call.from_user.id, None)
    try:
        page = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    await _render_support_inbox(call.message, page=page, edit=True)
    await call.answer()


@router.callback_query(F.data.startswith("support:view:"))
async def support_ticket_view(call: CallbackQuery):
    _pending_support_closes.pop(call.from_user.id, None)
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can view support tickets.", show_alert=True)
        return
    code = call.data.split(":", 2)[2].strip().upper()
    ticket = await repository.get_support_ticket(code)
    if not ticket:
        await call.answer("Ticket not found.", show_alert=True)
        return
    await call.message.edit_text(
        _support_ticket_text(ticket),
        parse_mode=ParseMode.HTML,
        reply_markup=_support_ticket_markup(ticket),
    )
    await call.answer()


@router.callback_query(F.data.startswith("support:open_prompt:"))
async def support_ticket_open_prompt(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can view support tickets.", show_alert=True)
        return
    try:
        page = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    _pending_support_open[call.from_user.id] = {
        "chat_id": call.message.chat.id,
        "message_id": call.message.message_id,
        "page": page,
    }
    await call.message.edit_text(
        "<b>Open Support Ticket</b>\n\nSend the ticket ID you copied (for example <code>NYR-000123</code>).\nSend /cancel to return to the inbox.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="← Back to Inbox", callback_data=f"support:page:{page}")
        ]]),
    )
    await call.answer("Send the ticket ID.")




@router.callback_query(F.data.startswith("support:reply:"))
async def support_ticket_reply_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can reply to support tickets.", show_alert=True)
        return
    code = call.data.split(":", 2)[2].strip().upper()
    ticket = await repository.get_support_ticket(code)
    if not ticket or ticket.get("status") == "closed":
        await call.answer("This ticket is no longer active.", show_alert=True)
        return
    _pending_support_replies[call.from_user.id] = code
    await call.message.answer(
        f"Replying to <b>{html.escape(code)}</b>. Send your response now, or /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Send your reply.")


@router.callback_query(F.data.startswith("support:autofix:"))
async def support_ticket_auto_fix(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can resolve tickets.", show_alert=True)
        return
    code = call.data.split(":", 2)[2].strip().upper()
    ticket = await repository.get_support_ticket(code)
    if not ticket or ticket.get("status") == "closed":
        await call.answer("This ticket is no longer active.", show_alert=True)
        return
    resolution = (
        f"Noyra Support — {code}\n\n"
        "Your issue has been resolved.\n\n"
        "Thank you for using Noyra AI.\n\n"
        "If you need help, contact Support anytime."
    )
    try:
        await call.bot.send_message(int(ticket["telegram_id"]), resolution)
    except Exception:
        logger.warning("[SUPPORT] Auto-fix notice could not be delivered for %s", code, exc_info=True)
        await call.answer("Could not notify the user. Ticket remains active.", show_alert=True)
        return
    closed = await repository.close_support_ticket(code)
    if not closed:
        await call.answer("The user was notified, but the ticket status changed. Refresh the inbox.", show_alert=True)
        return
    await call.answer("User notified and ticket closed.")
    await _render_support_inbox(call.message, edit=True)


@router.callback_query(F.data.startswith("support:close:"))
async def support_ticket_close(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only Super Admin can close tickets.", show_alert=True)
        return
    code = call.data.split(":", 2)[2].strip().upper()
    ticket = await repository.get_support_ticket(code)
    if not ticket or ticket.get("status") == "closed":
        await call.answer("Ticket already closed or not found.", show_alert=True)
        return
    _pending_support_closes[call.from_user.id] = {
        "ticket_code": code,
        "chat_id": call.message.chat.id,
        "message_id": call.message.message_id,
    }
    await call.message.edit_text(
        f"<b>Close Ticket {html.escape(code)}</b>\n\nSend the reason for closing this ticket. The user will receive this reason before the ticket is closed.\n\nSend /cancel to go back.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="← Back to Ticket", callback_data=f"support:view:{code}")
        ]]),
    )
    await call.answer("Send the closure reason.")


@router.callback_query(F.data == "user_help:faq")
async def user_help_faq(call: CallbackQuery):
    if await role_for(call.from_user.id) not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this option.", show_alert=True)
        return
    await call.message.edit_text(
        "<b>Noyra AI — Quick Help</b>\n\n"
        "<b>Sending X links</b>\n"
        "Paste a public X post link, with or without https://. You can send multiple links together.\n\n"
        "<b>Replies not generating</b>\n"
        "Check that the post is public and the link is valid. Previously used links may appear in a review screen.\n\n"
        "<b>Reply Mode and Custom Mode</b>\n"
        "Open My Persona to change your Reply Mode, Reply Style, or custom instructions. Custom Mode needs a saved custom prompt.\n\n"
        "<b>Credits</b>\n"
        "Open My Credits to check your balance and purchase credits.\n\n"
        "<b>Payment problems</b>\n"
        "Keep your transaction hash and payment network details. Contact Support if a payment is not reflected.\n\n"
        "Noyra generates replies for you to copy; it does not publish them.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(style="success",  text="Support", callback_data="user_support:start"),
                InlineKeyboardButton(style="success",  text="← Back", callback_data="user_help:open"),
            ],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "review_timer:open")
async def review_timer_open(call: CallbackQuery):
    if await role_for(call.from_user.id) != "user":
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    current = await repository.get_link_review_timeout(call.from_user.id)
    await call.message.edit_text(
        "<b>Review message timer</b>\n\nChoose how long unanswered duplicate/reused-link reviews remain available.",
        parse_mode=ParseMode.HTML,
        reply_markup=_review_timer_keyboard(current),
    )
    await call.answer()


@router.callback_query(F.data.startswith("review_timer:set:"))
async def review_timer_set(call: CallbackQuery):
    if await role_for(call.from_user.id) != "user":
        await call.answer("This option is for user accounts.", show_alert=True)
        return
    try:
        minutes = int(call.data.rsplit(":", 1)[-1])
        await repository.set_link_review_timeout(call.from_user.id, minutes)
    except (TypeError, ValueError):
        await call.answer("Choose 1, 5, or 10 minutes.", show_alert=True)
        return
    await call.message.edit_text(
        f"Review timer updated: {minutes} minute(s).",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="← Back", callback_data="review_timer:open")
        ]]),
    )
    await call.answer("Timer updated.")


@router.callback_query(F.data.startswith("link_review:"))
async def link_review_action(call: CallbackQuery):
    try:
        _, action, tweet_id = call.data.split(":", 2)
    except ValueError:
        await call.answer("Invalid review action.", show_alert=True)
        return

    key = (call.message.chat.id, call.message.message_id)
    pending = _pending_link_reviews.get(key)
    if not pending or int(pending["telegram_id"]) != int(call.from_user.id):
        await call.answer("This review has expired. Send the link again.", show_alert=True)
        return

    item = pending["items"].get(tweet_id)
    if not item:
        await call.answer("This link was already handled.", show_alert=True)
        return
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer("Your account cannot use this action.", show_alert=True)
        return

    if action == "skip":
        pending["items"].pop(tweet_id, None)
        await call.answer("Skipped.")
    elif action == "regenerate":
        if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
            await call.answer("Noyra AI is under maintenance. Your saved link remains available.", show_alert=True)
            await call.message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
            return
        await call.answer("Generating a fresh reply…")
        handled = False
        try:
            async with _generation_lock(call.from_user.id):
                remaining = await _external_daily_remaining(
                    role=role,
                    telegram_id=call.from_user.id,
                )
                if remaining == 0:
                    await call.message.answer(
                        "Your daily successful-reply allowance has been reached. "
                        "This link remains here until you choose an action."
                    )
                else:
                    payment_mode = role in {"user", "admin"}
                    credit_cost = await repository.get_reply_credit_cost(call.from_user.id, role) if payment_mode else 0
                    unlimited = await repository.has_unlimited_generation_access(call.from_user.id)
                    if payment_mode and not unlimited and await repository.get_credit_balance(call.from_user.id) < credit_cost:
                        await call.message.answer("You're out of credits. Use /purchase to top up. This review option remains available.")
                        resolved_results = []
                    else:
                        resolved_results = await resolve_tweet_links(
                            [item["url"]],
                            role=role,
                        )
                    if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                        await call.message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
                        return
                    resolved = resolved_results[0] if resolved_results else None
                    if not resolved_results:
                        pass
                    elif not isinstance(resolved, ResolvedTweet):
                        await call.message.answer(
                            str(resolved or "This X post could not be retrieved. The option remains available.")
                        )
                    else:
                        async with _typing_action(call.bot, call.message.chat.id):
                            generated = await generate_reply(
                                telegram_id=call.from_user.id,
                                tweet=resolved.as_dict(),
                                role=role,
                            )
                        await call.message.answer(
                            _result_block(resolved, generated),
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                        if payment_mode:
                            charged = await repository.debit_credits(
                                call.from_user.id,
                                credit_cost,
                                reference=f"reply:{generated.request_id}",
                            )
                            if not charged:
                                logger.error("[CREDITS] Review reply delivered but debit failed user=%s request=%s", call.from_user.id, generated.request_id)
                        handled = True
        except RuntimeError as exc:
            if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true" or "temporarily paused" in str(exc).lower():
                await call.message.answer(PROVIDER_PAUSE_USER_NOTICE)
            else:
                logger.exception("[REVIEW] Regeneration failed for Telegram ID %s", call.from_user.id)
                await call.message.answer("Could not regenerate this reply right now. The option remains available.")
        except Exception:
            logger.exception(
                "[REVIEW] Regeneration failed for Telegram ID %s",
                call.from_user.id,
            )
            await call.message.answer(
                "Could not regenerate this reply right now. The option remains available."
            )
        if handled:
            pending["items"].pop(tweet_id, None)
    else:
        await call.answer("Unknown action.", show_alert=True)
        return

    if pending["items"]:
        await call.message.edit_reply_markup(
            reply_markup=_link_review_keyboard(pending["items"])
        )
    else:
        _pending_link_reviews.pop(key, None)
        await call.message.edit_reply_markup(reply_markup=None)
        try:
            await call.message.edit_text(
                (call.message.text or "") + "\n\n<b>All review choices completed.</b>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass


def _reply_style_text(
    current: str,
) -> str:
    mode = (
        current
        if current in REPLY_STYLE_META
        else "balanced"
    )

    lines = [
        "Reply Style",
        "",
        "Choose your preferred reply length for external X posts.",
        "",
    ]

    for key in (
        "balanced",
        "standard",
        "detailed",
    ):
        meta = REPLY_STYLE_META[
            key
        ]

        marker = (
            " ✓"
            if key == mode
            else ""
        )

        lines.append(
            f"{meta['label']} - {meta['range']}{marker}"
        )

        if key != "detailed":
            lines.append(
                ""
            )

    lines.extend(
        [
            "",
            "Replies follow your selected style and the post's context.",
        ]
    )

    return "\n".join(
        lines
    )


def _reply_style_keyboard(
    current: str,
) -> InlineKeyboardMarkup:
    mode = (
        current
        if current in REPLY_STYLE_META
        else "balanced"
    )

    rows = []

    for key in (
        "balanced",
        "standard",
        "detailed",
    ):
        meta = REPLY_STYLE_META[
            key
        ]

        marker = (
            " ✓"
            if key == mode
            else ""
        )

        rows.append(
            [
                InlineKeyboardButton(style="success",  
                    text=(
                        f"{meta['label']} - "
                        f"{meta['range']}"
                        f"{marker}"
                    ),
                    callback_data=(
                        f"reply_style:set:{key}"
                    ),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(style="success",  
                text="← Back",
                callback_data="reply_style:back",
            )
        ]
    )

    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


@router.callback_query(F.data == "reply_style:open")
async def reply_style_open(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer(
            "Your Noyra account is currently unavailable. Please contact support.",
            show_alert=True,
        )
        return
    await _remember_user(call.from_user)
    current = await repository.get_creator_reply_style(call.from_user.id)
    await call.message.edit_text(
        _reply_style_text(current),
        reply_markup=_reply_style_keyboard(current),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_style:set:"))
async def reply_style_set(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer(
            "Your Noyra account is currently unavailable. Please contact support.",
            show_alert=True,
        )
        return
    mode = call.data.rsplit(":", 1)[-1].strip().lower()
    if mode not in REPLY_STYLE_META:
        await call.answer("Invalid reply style.", show_alert=True)
        return
    await repository.set_creator_reply_style(call.from_user.id, mode)
    await call.message.edit_text(
        _reply_style_text(mode),
        reply_markup=_reply_style_keyboard(mode),
    )
    await call.answer("Reply style updated.")


@router.callback_query(F.data == "reply_style:back")
async def reply_style_back(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"user", "admin", "super_admin"}:
        await call.answer(
            "Your Noyra account is currently unavailable. Please contact support.",
            show_alert=True,
        )
        return
    await user_persona_open(call)


def _manage_admins_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(style="success", 
                    text="Add Admin",
                    callback_data="reply_admin:add_admin",
                ),
                InlineKeyboardButton(style="success", 
                    text="Remove Admin",
                    callback_data="reply_admin:remove_admin",
                ),
            ],
            [
                InlineKeyboardButton(style="success", 
                    text="View Admins",
                    callback_data="reply_admin:view_admins",
                )
            ],
            [
                InlineKeyboardButton(style="success", 
                    text="← Back",
                    callback_data="reply_admin:status",
                )
            ],
        ]
    )

async def _show_user_management(call: CallbackQuery) -> None:
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    rows = [[
        InlineKeyboardButton(style="success",  text="View All Users", callback_data="reply_admin:users_all"),
        InlineKeyboardButton(style="success",  text="Search Users", callback_data="reply_admin:user_search"),
    ]]
    if role == "super_admin":
        rows.append([
            InlineKeyboardButton(style="success",  text="Suspend User", callback_data="reply_admin:suspend_search")
        ])
    rows.append([
        InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")
    ])
    await call.message.edit_text(
        "<b>User Management</b>\n\n"
        "Browse accounts or search by Noyra User ID, Telegram ID, or username."
        + ("\nOnly Super Admin can change account status." if role != "super_admin" else ""),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


def _format_registered_at(value) -> str:
    if not value:
        return "Unknown"
    try:
        if isinstance(value, datetime):
            registered_at = value
        else:
            raw_value = str(value).strip()
            registered_at = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
        # Keep the date compact and the time readable instead of exposing
        # the database's full ISO timestamp.
        return registered_at.strftime("%b • %-d • %Y · %-I:%M %p")
    except (TypeError, ValueError, OverflowError):
        return str(value)


async def _render_user_profile(target, user: dict, *, viewer_role: str) -> None:
    username = str(user.get("username") or "").strip()
    display_name = str(user.get("display_name") or username or "Unknown")
    status = str(user.get("account_status") or "active").lower()
    user_id = str(user.get("user_id") or "Pending")
    telegram_id = int(user["telegram_id"])
    username_line = f"\nUsername: @{html.escape(username)}" if username else ""
    balances = await repository.get_credit_balances(telegram_id)
    subscription_info = await subscriptions.profile_details(telegram_id)
    current_sub = subscription_info.get("subscription")
    plan_line = (
        f"\nSubscription: <b>{html.escape(str(current_sub['plan_name']))}</b>"
        f"\nSubscription expiry: <b>{current_sub['expires_at'].strftime('%d %b %Y, %H:%M UTC')}</b>"
        if current_sub else "\nSubscription: <b>None active</b>"
    )
    whitelist_line = "\nWhitelist: <b>Enabled</b>" if subscription_info["whitelisted"] else "\nWhitelist: Off"
    payment_history = subscription_info.get("payments") or []
    payment_line = ""
    if payment_history:
        payment_line = "\nRecent subscription payments:\n" + "\n".join(
            f"• {html.escape(str(p['amount']))} {html.escape(str(p['token_symbol']))} · {p['created_at'].strftime('%d %b %Y')}"
            for p in payment_history[:3]
        )

    body = (
        "<b>Noyra User Profile</b>\n\n"
        f"Name: {html.escape(display_name)}{username_line}\n"
        f"Noyra User ID: <code>{html.escape(user_id)}</code>\n"
        f"Telegram ID: <code>{telegram_id}</code>\n"
        f"Registered: {html.escape(_format_registered_at(user.get('created_at')))}\n"
        f"Status: <b>{html.escape(status.title())}</b>\n"
        f"Role: <b>{html.escape(str(user.get('role') or 'user').replace('_', ' ').title())}</b>\n\n"
        f"Successful generations today: {int(user.get('generations_today') or 0)}\n"
        f"Successful generations total: {int(user.get('generations_total') or 0)}\n\n"
        f"Available credits: <b>{balances['total']:,}</b>\n"
        + (
            "Generation: <b>Unlimited (active subscription)</b>\n"
            if balances.get("unlimited") and str(user.get("role") or "").lower() == "admin"
            else "Generation: <b>Unlimited (whitelist)</b>\n"
            if balances.get("unlimited")
            else f"Daily allowance: <b>{min(int(balances['daily']), int(balances['daily_limit'])):,}/{balances['daily_limit']:,}</b>\n"
        )
        + f"Purchased / bonus credits: <b>{balances['purchased']:,}</b>"
        + f"{plan_line}{whitelist_line}{payment_line}"
    )
    rows = []
    target_role = str(user.get("role") or "user").lower()
    can_manage_subscription = viewer_role in {"admin", "super_admin"} and target_role in {"user", "admin"}
    if viewer_role == "super_admin":
        white_label = "Remove Insider" if subscription_info["whitelisted"] else "Enable Insider"
        rows.append([InlineKeyboardButton(style="success",  text=white_label, callback_data=f"reply_admin:subscription:whitelist:{telegram_id}")])
    if can_manage_subscription:
        if subscription_info["whitelisted"]:
            rows.append([
                InlineKeyboardButton(style="success",  text="3 Months", callback_data=f"reply_admin:subscription:3m:{telegram_id}"),
                InlineKeyboardButton(style="success",  text="6 Months", callback_data=f"reply_admin:subscription:6m:{telegram_id}"),
            ])
            rows.append([InlineKeyboardButton(style="success",  text="1 Year", callback_data=f"reply_admin:subscription:1y:{telegram_id}")])
        else:
            rows.append([
                InlineKeyboardButton(style="success",  text="1 Month · $3", callback_data=f"reply_admin:subscription:standard_1m:{telegram_id}"),
                InlineKeyboardButton(style="success",  text="3 Months · $7", callback_data=f"reply_admin:subscription:standard_3m:{telegram_id}"),
            ])
            rows.append([InlineKeyboardButton(style="success",  text="6 Months · $12", callback_data=f"reply_admin:subscription:standard_6m:{telegram_id}")])
        if current_sub and (
            viewer_role == "super_admin"
            or int(current_sub.get("activated_by") or 0) == int(target.from_user.id if isinstance(target, CallbackQuery) else 0)
        ):
            rows.append([InlineKeyboardButton(style="success",  text="Remove Granted Subscription", callback_data=f"reply_admin:subscription:remove:{telegram_id}")])
    if viewer_role == "super_admin" and str(user.get("role", "user")).lower() == "user":
        rows.append([
            InlineKeyboardButton(style="success",  text="Send Credit", callback_data=f"reply_admin:gift_user:{telegram_id}"),
            InlineKeyboardButton(style="success",  text="ADJ Credit", callback_data=f"reply_admin:adj_user:{telegram_id}"),
        ])
    if viewer_role == "super_admin" and str(user.get("role", "user")).lower() == "user":
        label, action = ("Restore Account", "active") if status == "suspended" else ("Suspend Account", "suspended")
        rows.append([InlineKeyboardButton(style="success",  text=label,
            callback_data=f"reply_admin:user_status:{telegram_id}:{action}")])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:users")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await target.answer(body, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _open_user_profile(target, identifier: str, *, viewer_role: str) -> None:
    try:
        user = await repository.find_user_account(identifier)
        if not user:
            await target.answer("No matching user was found. Check the ID or username and try again.")
            return
        await _render_user_profile(target, dict(user), viewer_role=viewer_role)
    except Exception:
        logger.exception(
            "[USER SEARCH] Failed to load profile for identifier=%r viewer=%s",
            identifier,
            viewer_role,
        )
        await target.answer(
            "I found a problem while loading that account. The error has been logged; please try again shortly."
        )


@router.callback_query(F.data == "reply_admin:users")
async def reply_admin_users(call: CallbackQuery):
    await _clear_admin_user_search_session(int(call.from_user.id))
    _pending_admin_actions.pop(int(call.from_user.id), None)
    await _save_user_workflow_state(int(call.from_user.id))
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    await _show_user_management(call)
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:users_all"))
async def reply_admin_users_all(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    try:
        offset = int(call.data.rsplit(":", 1)[1]) if call.data.count(":") > 1 else 0
    except ValueError:
        offset = 0
    page_size = 10
    users = await repository.list_user_accounts(page_size, offset)
    lines = [
        "<b>Registered Noyra Users</b>",
        f"Showing {offset + 1}–{offset + len(users)}",
        "",
    ]
    user_records = []
    for index, user in enumerate(users, start=offset + 1):
        username = str(user.get("username") or "").strip()
        display_name = str(user.get("display_name") or "Unknown").strip()
        username_label = f"@{username}" if username else display_name
        user_id = str(user.get("user_id") or "Pending")
        status = str(user.get("account_status") or "active").title()
        user_records.append(
            f"<b>{index}. {html.escape(username_label)}</b> · "
            f"Status: <b>{html.escape(status)}</b> · "
            f"ID: <code>{html.escape(user_id)}</code>"
        )
    if user_records:
        lines.append("\n\n\n".join(user_records))
    else:
        lines.append("No more registered users.")
    navigation = []
    if offset > 0:
        navigation.append(InlineKeyboardButton(style="success",  
            text="← Previous", callback_data=f"reply_admin:users_all:{max(0, offset-page_size)}"))
    if len(users) == page_size:
        navigation.append(InlineKeyboardButton(style="success",  
            text="Next →", callback_data=f"reply_admin:users_all:{offset+page_size}"))
    rows = [navigation] if navigation else []
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:users")])
    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:user_search")
async def reply_admin_user_search(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    _pending_admin_actions[call.from_user.id] = "user_search"
    await _save_admin_user_search_session(int(call.from_user.id), "user_search", call.message.message_id)
    await _save_user_workflow_state(int(call.from_user.id))
    await call.message.edit_text("<b>Search Users</b>\n\nSend a Noyra User ID, Telegram ID, or username.",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:users"))
    await call.answer()


@router.callback_query(F.data == "reply_admin:suspend_search")
async def reply_admin_suspend_search(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_admin_actions[call.from_user.id] = "user_suspend_search"
    await _save_admin_user_search_session(int(call.from_user.id), "user_suspend_search", call.message.message_id)
    await _save_user_workflow_state(int(call.from_user.id))
    await call.message.edit_text("<b>Suspend User</b>\n\nSearch by Noyra User ID, Telegram ID, or username. "
        "You will review the profile before changing its status.",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:users"))
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:user:"))
async def reply_admin_open_user(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    try:
        target_id = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid user selection.", show_alert=True)
        return
    user = await repository.get_user_profile(target_id)
    if not user:
        await call.answer("User not found.", show_alert=True)
        return
    await _render_user_profile(call, dict(user), viewer_role=role)
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:user_status:"))
async def reply_admin_user_status(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Only the Super Admin can suspend or restore users.", show_alert=True)
        return
    parts = call.data.split(":")
    if len(parts) != 4:
        await call.answer("Invalid user selection.", show_alert=True)
        return
    try:
        target_id = int(parts[2])
    except ValueError:
        await call.answer("Invalid user ID.", show_alert=True)
        return
    status = parts[3]
    target = await repository.get_user_account(target_id)
    if not target or str(target["role"]).lower() != "user":
        await call.answer("Only ordinary user accounts can be changed.", show_alert=True)
        return
    if status not in {"active", "suspended"}:
        await call.answer("Invalid account status.", show_alert=True)
        return
    previous_status = str(target.get("account_status") or "active").lower()
    if not await repository.set_user_account_status(target_id, status):
        await call.answer("Account status was not changed.", show_alert=True)
        return

    # Notify the affected user only when their account actually changes state.
    if previous_status != status:
        try:
            if status == "suspended":
                await call.bot.send_message(
                    target_id,
                    "<b>Account Suspension Notice</b>\n\n"
                    "Your Noyra AI account has been suspended. Reply generation "
                    "and access to your account are currently unavailable.\n\n"
                    "If you think this is a mistake, please contact @Oaaketh.",
                    parse_mode=ParseMode.HTML,
                )
            else:
                restore_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Dashboard",
                        callback_data="user_dashboard:open",
                    ),
                    InlineKeyboardButton(style="success",  text="My Persona",
                        callback_data="user_persona:open",
                    ),
                ]])
                await call.bot.send_message(
                    target_id,
                    "<b>Account Restored</b>\n\n"
                    "Your Noyra AI account has been restored. You can now "
                    "continue using Noyra AI.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=restore_keyboard,
                )
        except Exception:
            logger.exception(
                "[ACCOUNT_STATUS] Could not send %s notification to user %s",
                status, target_id,
            )

    await call.answer("User restored." if status == "active" else "User suspended.")
    updated = await repository.get_user_profile(target_id)
    await _render_user_profile(call, dict(updated), viewer_role="super_admin")



def _user_gift_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="usergift:cancel")
    ]])


@router.callback_query(F.data == "usergift:start")
async def user_gift_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "user":
        await call.answer("Credit gifting is available to standard user accounts.", show_alert=True)
        return
    _pending_user_gifts[call.from_user.id] = {"step": "recipient"}
    await call.message.answer(
        "<b>Gift Credits</b>\n\nSend a friend's Noyra ID, Telegram username, or Telegram ID.",
        parse_mode=ParseMode.HTML,
        reply_markup=_user_gift_cancel_keyboard(),
    )
    await call.answer()


@router.message(Command("gift"))
async def user_gift_command(message: Message):
    if await role_for(message.from_user.id) != "user":
        await message.answer("Credit gifting is available to standard user accounts.")
        return
    _pending_user_gifts[message.from_user.id] = {"step": "recipient"}
    await message.answer(
        "<b>Gift Credits</b>\n\nSend a friend's Noyra ID, Telegram username, or Telegram ID.",
        parse_mode=ParseMode.HTML,
        reply_markup=_user_gift_cancel_keyboard(),
    )


async def _handle_user_gift_input(message: Message) -> bool:
    sender_id = int(message.from_user.id)
    pending = _pending_user_gifts.get(sender_id)
    if not pending:
        return False
    if await role_for(sender_id) != "user":
        _pending_user_gifts.pop(sender_id, None)
        return False
    raw = (message.text or "").strip()
    if raw.lower() == "/cancel":
        _pending_user_gifts.pop(sender_id, None)
        await message.answer("Gift cancelled.")
        return True

    if pending.get("step") == "recipient":
        user = await repository.find_user_account(raw)
        if not user or str(user.get("role", "user")).lower() != "user":
            await message.answer("I couldn't find that active Noyra user. Try another ID.", reply_markup=_user_gift_cancel_keyboard())
            return True
        recipient_id = int(user["telegram_id"])
        if recipient_id == sender_id:
            await message.answer("You can't gift credits to yourself. Send another recipient.", reply_markup=_user_gift_cancel_keyboard())
            return True
        pending["recipient_id"] = recipient_id
        pending["user"] = dict(user)
        pending["step"] = "amount"
        name = html.escape(str(user.get("display_name") or user.get("username") or recipient_id))
        available = await repository.get_giftable_balance(sender_id)
        await message.answer(
            f"<b>Recipient:</b> {name}\n"
            f"<b>Noyra ID:</b> <code>{html.escape(str(user.get('user_id') or ''))}</code>\n\n"
            f"How many credits? <b>{available:,}</b> transferable credits available.",
            parse_mode=ParseMode.HTML,
            reply_markup=_user_gift_cancel_keyboard(),
        )
        return True

    if pending.get("step") == "amount":
        if not raw.isdigit() or int(raw) < 1:
            await message.answer("Enter a positive whole credit amount.", reply_markup=_user_gift_cancel_keyboard())
            return True
        amount = int(raw)
        available = await repository.get_giftable_balance(sender_id)
        if amount > available:
            await message.answer(
                f"You can gift up to {available:,} credits. Launch/referral bonuses and daily free credits aren't transferable.",
                reply_markup=_user_gift_cancel_keyboard(),
            )
            return True
        pending["amount"] = amount
        pending["step"] = "confirm"
        user = pending["user"]
        name = html.escape(str(user.get("display_name") or user.get("username") or pending["recipient_id"]))
        await message.answer(
            "<b>Confirm Gift</b>\n\n"
            f"To: {name}\n"
            f"Credits: <b>{amount:,}</b>\n"
            f"Giftable balance after: <b>{available - amount:,}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(style="success",  text="Confirm Gift", callback_data="usergift:confirm")],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="usergift:cancel")],
            ]),
        )
        return True
    return False


@router.callback_query(F.data == "usergift:cancel")
async def user_gift_cancel(call: CallbackQuery):
    _pending_user_gifts.pop(call.from_user.id, None)
    await call.message.edit_text("Gift cancelled.")
    await call.answer()


@router.callback_query(F.data == "usergift:confirm")
async def user_gift_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "user":
        await call.answer("Standard user access is required.", show_alert=True)
        return
    pending = _pending_user_gifts.get(call.from_user.id)
    if not pending or pending.get("step") != "confirm":
        await call.answer("This gift request expired. Start /gift again.", show_alert=True)
        return
    amount = int(pending["amount"])
    recipient_id = int(pending["recipient_id"])
    gift_id = str(uuid.uuid4())
    try:
        await repository.create_credit_gift(
            call.from_user.id, recipient_id, amount, gift_id=gift_id
        )
    except ValueError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("[GIFT] Could not create user gift sender=%s recipient=%s", call.from_user.id, recipient_id)
        await call.answer("Gift could not be created. Your credits were not transferred.", show_alert=True)
        return
    _pending_user_gifts.pop(call.from_user.id, None)
    recipient_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="Claim Gift", callback_data=f"usergift:claim:{gift_id}")]
    ])
    sender_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="Reverse Gift", callback_data=f"usergift:reverse:{gift_id}")]
    ])
    sender_name = html.escape(_display_name_from_user(call.from_user))
    recipient_notified = True
    try:
        await call.bot.send_message(
            recipient_id,
            "🎁 <b>You received a Noyra credit gift!</b>\n\n"
            f"<b>{sender_name}</b> sent you <b>{amount:,} credits</b>.\n"
            "Claim it to add the credits to your transferable wallet.",
            parse_mode=ParseMode.HTML,
            reply_markup=recipient_markup,
        )
    except Exception:
        recipient_notified = False
        logger.warning("[GIFT] Recipient notification failed gift=%s recipient=%s", gift_id, recipient_id, exc_info=True)
    try:
        await call.bot.send_message(
            call.from_user.id,
            f"🎁 Gift of <b>{amount:,} credits</b> sent. It is pending until claimed.",
            parse_mode=ParseMode.HTML,
            reply_markup=sender_markup,
        )
    except Exception:
        logger.warning("[GIFT] Sender notification failed gift=%s sender=%s", gift_id, call.from_user.id, exc_info=True)
    notice = (
        "The recipient has been notified."
        if recipient_notified
        else "Telegram could not deliver the recipient notification; you can reverse this pending gift below."
    )
    await call.message.edit_text(
        f"Gift request created: <b>{amount:,} credits</b>. {notice}",
        parse_mode=ParseMode.HTML,
    )
    await call.answer("Gift sent for claiming.")


@router.callback_query(F.data.startswith("usergift:claim:"))
async def user_gift_claim(call: CallbackQuery):
    gift_id = call.data.rsplit(":", 1)[-1]
    result = await repository.claim_credit_gift(gift_id, call.from_user.id)
    if not result:
        await call.answer("This gift isn't assigned to your account.", show_alert=True)
        return
    if result["status"] != "claimed":
        await call.answer(f"This gift is already {result['status']}.", show_alert=True)
        return
    await call.message.edit_reply_markup(reply_markup=None)
    balance = await repository.get_credit_balance(call.from_user.id)
    await call.message.answer(
        f"🎉 <b>Gift claimed!</b> {int(result['amount']):,} credits added. Your available balance is {balance:,}.",
        parse_mode=ParseMode.HTML,
    )
    try:
        await call.bot.send_message(
            int(result["sender_telegram_id"]),
            f"Your gift of <b>{int(result['amount']):,} credits</b> has been claimed.",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.info("[GIFT] Sender claim notification failed", exc_info=True)
    await call.answer("Gift claimed.")


@router.callback_query(F.data.startswith("usergift:reverse:"))
async def user_gift_reverse(call: CallbackQuery):
    gift_id = call.data.rsplit(":", 1)[-1]
    result = await repository.reverse_credit_gift(gift_id, call.from_user.id)
    if not result:
        await call.answer("Only the sender can reverse this gift.", show_alert=True)
        return
    if result["status"] != "reversed":
        await call.answer(f"This gift is already {result['status']}.", show_alert=True)
        return
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.edit_text("Gift reversed. Your credits have been returned.")
    try:
        await call.bot.send_message(
            int(result["recipient_telegram_id"]),
            "This pending Noyra credit gift was reversed by the sender.",
        )
    except Exception:
        logger.info("[GIFT] Recipient reversal notification failed", exc_info=True)
    await call.answer("Gift reversed.")




@router.callback_query(F.data.startswith("reply_admin:adj_user:"))
async def reply_admin_adjust_user(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        target_id = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid user.", show_alert=True)
        return
    user = await repository.get_user_profile(target_id)
    if not user or str(user.get("role", "user")).lower() != "user":
        await call.answer("Only ordinary user accounts can be adjusted.", show_alert=True)
        return
    _pending_admin_actions[call.from_user.id] = "adj_menu"
    _pending_credit_gifts[call.from_user.id] = {"target_id": target_id, "user": dict(user)}
    await _save_user_workflow_state(int(call.from_user.id))
    await call.message.edit_text(
        "<b>Adjust Credit</b>\n\nChoose an adjustment for this user.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="NT Credit", callback_data="reply_admin:adj_nt"),
             InlineKeyboardButton(style="success",  text="DD Credit", callback_data="reply_admin:adj_dd")],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data=f"reply_admin:user:{target_id}")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.in_({"reply_admin:adj_nt", "reply_admin:adj_dd"}))
async def reply_admin_adjust_choice(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_credit_gifts.get(call.from_user.id)
    if not pending:
        await call.answer("Adjustment session expired. Open the user profile again.", show_alert=True)
        return
    if call.data == "reply_admin:adj_dd":
        await call.message.edit_text(
            "<b>Deduct Credits</b>\n\n"
            "Choose which credit balance to deduct. Only the selected balance will be reduced.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="P•C", callback_data="reply_admin:adj_dd_pool:pc"),
                    InlineKeyboardButton(style="success",  text="G•C", callback_data="reply_admin:adj_dd_pool:gc"),
                ],
                [InlineKeyboardButton(style="success",  text="← Back", callback_data=f"reply_admin:adj_user:{pending['target_id']}")],
            ]),
        )
        await call.answer()
        return
    pending["adjust_mode"] = "nt"
    _pending_admin_actions[call.from_user.id] = "adj_input"
    await _save_user_workflow_state(int(call.from_user.id))
    name = html.escape(str(pending["user"].get("display_name") or pending["target_id"]))
    prompt = (
        "Enter an amount to lock, <code>All</code> to lock all transferable credits, "
        "or <code>Unlock</code> to make credits transferable."
    )
    await call.message.edit_text(
        f"<b>NT Credit</b>\n\nUser: {name}\n\n{prompt}\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard(f'reply_admin:user:{pending["target_id"]}'),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:adj_dd_pool:"))
async def reply_admin_adjust_dd_pool(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_credit_gifts.get(call.from_user.id)
    if not pending:
        await call.answer("Adjustment session expired. Open the user profile again.", show_alert=True)
        return
    pool = call.data.rsplit(":", 1)[-1].lower()
    if pool not in {"pc", "gc"}:
        await call.answer("Invalid credit balance.", show_alert=True)
        return
    pending["adjust_mode"] = f"dd_{pool}"
    _pending_admin_actions[call.from_user.id] = "adj_input"
    await _save_user_workflow_state(int(call.from_user.id))
    name = html.escape(str(pending["user"].get("display_name") or pending["target_id"]))
    label = "P•C · Paid Credits" if pool == "pc" else "G•C · Gift Credits"
    prompt = (
        f"Enter the amount to deduct from {label}, or <code>All</code> to deduct that entire balance."
    )
    await call.message.edit_text(
        f"<b>{label} Deduction</b>\n\nUser: {name}\n\n{prompt}\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard(f"reply_admin:adj_user:{pending['target_id']}"),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gift")
async def reply_admin_gift_prompt(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.message.edit_text(
        "<b>Send Credit</b>\n\nChoose how these credits should be issued.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="P•C", callback_data="reply_admin:credit_mode:purchase"),
             InlineKeyboardButton(style="success",  text="G•C", callback_data="reply_admin:credit_mode:gift")],
            [InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:credit_mode:"))
async def reply_admin_credit_mode(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    mode = call.data.rsplit(":", 1)[-1]
    if mode not in {"purchase", "gift"}:
        await call.answer("Invalid credit type.", show_alert=True)
        return
    _pending_credit_gifts.pop(call.from_user.id, None)
    _pending_admin_actions[call.from_user.id] = "purchase_target" if mode == "purchase" else "gift_target"
    label = "P•C · Purchased Credit" if mode == "purchase" else "G•C · Gift Credit"
    await call.message.edit_text(
        f"<b>{label}</b>\n\nSend the recipient's Noyra User ID, Telegram username, or Telegram ID.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:gift"),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:gift_user:"))
async def reply_admin_gift_user(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        target_id = int(call.data.rsplit(":", 1)[-1])
    except ValueError:
        await call.answer("Invalid recipient.", show_alert=True)
        return
    user = await repository.get_user_profile(target_id)
    if not user or str(user.get("role", "user")).lower() != "user":
        await call.answer("Only registered user accounts can receive gifts.", show_alert=True)
        return
    _pending_credit_gifts[call.from_user.id] = {
        "target_id": target_id,
        "user": dict(user),
        "credit_mode": "gift",
        "return_route": f"reply_admin:user:{target_id}",
    }
    _pending_admin_actions[call.from_user.id] = "gift_amount"
    name = html.escape(str(user.get("display_name") or user.get("username") or target_id))
    await call.message.edit_text(
        f"<b>Send Credit</b>\n\nRecipient: {name}\nNoyra ID: <code>{html.escape(str(user.get('user_id') or ''))}</code>\nTelegram ID: <code>{target_id}</code>\n\nSend the number of credits to gift.\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard(f"reply_admin:user:{target_id}"),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:gift_confirm:"))
async def reply_admin_gift_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_credit_gifts.get(call.from_user.id)
    if not pending:
        await call.answer("This gift request expired. Start again.", show_alert=True)
        return
    return_route = str(pending.get("return_route") or "user_dashboard:open")
    try:
        amount = int(call.data.rsplit(":", 1)[-1])
        target_id = int(pending["target_id"])
        if amount != int(pending.get("amount", 0)):
            await call.answer("Gift amount does not match the confirmed request.", show_alert=True)
            return
        user = pending["user"]
    except (ValueError, KeyError, TypeError):
        await call.answer("Invalid gift request.", show_alert=True)
        return
    if amount < 1 or amount > 1_000_000_000:
        await call.answer("Invalid credit amount.", show_alert=True)
        return
    credit_mode = str(pending.get("credit_mode") or "gift")
    reference = f"admin-{credit_mode}:{call.from_user.id}:{target_id}:{uuid.uuid4().hex}"
    try:
        if credit_mode == "purchase":
            purchase_result = await repository.add_purchase_credits(
                target_id, amount, reference=reference, admin_telegram_id=call.from_user.id
            )
            granted = True
        else:
            purchase_result = None
            granted = await repository.add_credits(
                target_id, amount, reference=reference,
                description="Manual credit gift",
                metadata={"source": "admin_gift", "admin_telegram_id": call.from_user.id},
            )
    except Exception:
        logger.exception("Admin credit gift failed: admin=%s target=%s", call.from_user.id, target_id)
        await call.answer("Credit gift failed. No success was recorded.", show_alert=True)
        return
    if not granted:
        await call.answer("This gift was already processed.", show_alert=True)
        return
    _pending_credit_gifts.pop(call.from_user.id, None)
    _pending_admin_actions.pop(call.from_user.id, None)
    is_purchase = credit_mode == "purchase"
    campaign_start = datetime(2026, 12, 5, tzinfo=timezone.utc)
    campaign_end = datetime(2026, 12, 12, tzinfo=timezone.utc)
    now_utc = datetime.now(timezone.utc)
    campaign_bonus = (amount * 25) // 100 if is_purchase and campaign_start <= now_utc < campaign_end else 0
    bonus_added = False
    if campaign_bonus:
        try:
            bonus_added = await repository.add_credits(
                target_id, campaign_bonus,
                reference=f"credit-bonus-7d:admin-pc:{reference}",
                description="7-day 25% campaign bonus on Super Admin P•C grant",
                metadata={"source": "credit_bonus_7d_admin_purchase", "percent": 25,
                         "purchased_credits": amount, "bonus_credits": campaign_bonus,
                         "admin_telegram_id": call.from_user.id},
            )
        except Exception:
            logger.exception("[CREDIT BONUS] Admin P•C bonus failed: admin=%s target=%s", call.from_user.id, target_id)
    credited_total = amount + (campaign_bonus if bonus_added else 0)
    new_balance = await repository.get_credit_balance(target_id)
    notified = True
    try:
        if is_purchase:
            purchase_details = (
                f"🎉 Campaign bonus: +{campaign_bonus:,} credits\n"
                f"Total added: {credited_total:,} credits."
                if bonus_added
                else f"{amount:,} credits have been added to your balance."
            )
            notice = (
                "<code>💳 Noyra AI credits purchased!\n"
                f"Purchased: {amount:,} credits.\n\n"
                f"{purchase_details}</code>"
            )
        else:
            notice = (
                "🎁 <b>Noyra credit gift!</b>\n"
                f"You received <b>{amount:,} credits</b> from the Noyra team."
            )
        notice_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
            InlineKeyboardButton(style="success",  text="My persona", callback_data="user_persona:open"),
        ]])
        await call.bot.send_message(
            target_id, notice, parse_mode=ParseMode.HTML, reply_markup=notice_keyboard
        )
    except Exception:
        notified = False
        logger.info("Credit notification could not be delivered: target=%s", target_id, exc_info=True)

    commission_info = (purchase_result or {}).get("referral_commission") if is_purchase else None
    if commission_info:
        referrer_id = int(commission_info["referrer_telegram_id"])
        try:
            await call.bot.send_message(
                referrer_id,
                "🎉 <b>Referral commission received!</b>\n\n"
                f"+{int(commission_info['commission']):,} credits ({int(commission_info['percent'])}%).",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.warning("[REFERRAL] P•C commission notification failed for referrer %s", referrer_id, exc_info=True)

    name = html.escape(str(user.get("display_name") or user.get("username") or target_id))
    title = "Credit Purchase Completed" if is_purchase else "Credit Gift Completed"
    action_label = "Purchased" if is_purchase else "Gifted"
    await call.message.edit_text(
        f"<b>{title}</b>\n\n"
        f"Recipient: {name}\nTelegram ID: <code>{target_id}</code>\n"
        f"{action_label}: <b>{amount:,} credits</b>\n"
        f"New balance: <b>{new_balance:,} credits</b>\n"
        f"User notification: {'Sent' if notified else 'Could not be delivered'}",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard(return_route),
    )
    await call.answer("Credits issued.")


@router.message(Command("mode", ignore_case=True))
async def admin_check_user_mode_command(message: Message, command: CommandObject):
    """Read-only Super Admin lookup for a user's saved reply mode."""
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Super Admin access is required.")
        return

    identifier = str(command.args or "").strip()
    if not identifier:
        await message.answer(
            "Usage: <code>/mode TG_ID</code> or <code>/mode N-XXXXXXXX</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    user = await repository.find_user_account(identifier)
    if not user:
        await message.answer("No Noyra account was found for that ID.")
        return

    telegram_id = int(user["telegram_id"])
    role = str(user.get("role") or "user").strip().lower()
    mode = await repository.get_creator_reply_mode(telegram_id, role)
    mode_label, price, detail = _REPLY_MODE_DETAILS.get(
        mode, (mode.title(), "Unknown", "No mode description available")
    )

    lines = [
        "<b>User Reply Mode</b>",
        "",
        f"Noyra ID: <code>{html.escape(str(user.get('user_id') or 'Unavailable'))}</code>",
        f"Telegram ID: <code>{telegram_id}</code>",
        f"Role: <b>{html.escape(role.replace('_', ' ').title())}</b>",
        f"Account: <b>{html.escape(str(user.get('account_status') or 'Unknown').title())}</b>",
        f"Reply Mode: <b>{html.escape(mode_label)}</b>",
        f"Cost: {html.escape(price)}",
        html.escape(detail),
    ]
    if mode == "custom":
        custom_prompt = await repository.get_creator_custom_prompt(telegram_id)
        lines.append(
            f"Custom prompt: <b>{'Saved' if str(custom_prompt or '').strip() else 'Not saved'}</b>"
        )

    lines.extend(["", "<i>View only. No user settings were changed.</i>"])
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("lastbroadcast", ignore_case=True))
async def admin_last_broadcast_command(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Super Admin access is required.")
        return
    run = await repository.get_last_admin_broadcast()
    if not run:
        await message.answer("No tracked manual broadcasts have been sent yet.")
        return
    created = run.get("created_at")
    created_label = created.strftime("%d %b %Y, %H:%M UTC") if created and hasattr(created, "strftime") else "Unknown"
    tracked = int(run.get("tracked_deliveries") or 0)
    deleted = int(run.get("deleted_deliveries") or 0)
    await message.answer(
        "<b>Latest Manual Broadcast</b>\n\n"
        f"Broadcast ID: <code>{int(run['id'])}</code>\n"
        f"Sent: <b>{created_label}</b>\n"
        f"Recipients: <b>{int(run.get('recipient_count') or 0):,}</b>\n"
        f"Delivered: <b>{int(run.get('delivered_count') or 0):,}</b>\n"
        f"Tracked messages: <b>{tracked:,}</b>\n"
        f"Already deleted: <b>{deleted:,}</b>\n"
        f"Failed / unreachable: <b>{int(run.get('failed_count') or 0):,}</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        await message.bot.copy_message(
            chat_id=int(message.chat.id),
            from_chat_id=int(run["source_chat_id"]),
            message_id=int(run["source_message_id"]),
        )
    except Exception:
        logger.info("[BROADCAST] Could not copy source message for broadcast %s", run["id"], exc_info=True)
        await message.answer("The original announcement is no longer available to preview.")
    await message.answer(
        "To remove this broadcast from recipient chats, use /deletelastbroadcast."
    )


@router.message(Command("deletelastbroadcast", ignore_case=True))
async def admin_delete_last_broadcast_command(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Super Admin access is required.")
        return
    run = await repository.get_last_admin_broadcast()
    if not run:
        await message.answer("No tracked manual broadcast is available to delete.")
        return
    pending = await repository.list_pending_admin_broadcast_deletions(int(run["id"]))
    if not pending:
        await message.answer("The latest tracked broadcast has no remaining messages to delete.")
        return
    await message.answer(
        "<b>Delete Latest Broadcast?</b>\n\n"
        f"Broadcast ID: <code>{int(run['id'])}</code>\n"
        f"Recipient messages remaining: <b>{len(pending):,}</b>\n\n"
        "This will attempt to delete the copied announcement from every tracked recipient chat.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="danger",  text="Confirm Delete", callback_data=f"reply_admin:broadcast_delete_confirm:{int(run['id'])}")],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data="reply_admin:broadcast_delete_cancel")],
        ]),
    )


@router.callback_query(F.data.startswith("reply_admin:broadcast_delete_confirm:"))
async def admin_delete_last_broadcast_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        broadcast_id = int(call.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await call.answer("Invalid broadcast ID.", show_alert=True)
        return
    latest = await repository.get_last_admin_broadcast()
    if not latest or int(latest["id"]) != broadcast_id:
        await call.answer("This is no longer the latest broadcast. Check /lastbroadcast.", show_alert=True)
        return
    pending = await repository.list_pending_admin_broadcast_deletions(broadcast_id)
    if not pending:
        await call.message.edit_text("There are no remaining tracked messages to delete.")
        await call.answer()
        return
    await call.answer("Broadcast deletion started.")
    deleted = 0
    failed = 0
    for item in pending:
        recipient_id = int(item["recipient_telegram_id"])
        try:
            await call.bot.delete_message(
                chat_id=recipient_id,
                message_id=int(item["message_id"]),
            )
            await repository.mark_admin_broadcast_delivery_deleted(broadcast_id, recipient_id)
            deleted += 1
        except Exception as exc:
            failed += 1
            await repository.mark_admin_broadcast_delivery_delete_error(
                broadcast_id, recipient_id, str(exc)
            )
            logger.debug("[BROADCAST] Could not delete broadcast=%s recipient=%s", broadcast_id, recipient_id, exc_info=True)
        await asyncio.sleep(0.04)
    await call.message.edit_text(
        "<b>Broadcast Deletion Finished</b>\n\n"
        f"Deleted: <b>{deleted:,}</b>\n"
        f"Could not delete: <b>{failed:,}</b>\n"
        f"Broadcast ID: <code>{broadcast_id}</code>",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "reply_admin:broadcast_delete_cancel")
async def admin_delete_last_broadcast_cancel(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.message.edit_text("Broadcast deletion cancelled.")
    await call.answer()


@router.callback_query(F.data == "reply_admin:broadcast")
async def reply_admin_broadcast_prompt(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_admin_actions[call.from_user.id] = "broadcast_content"
    await call.message.edit_text(
        "<b>Broadcast Announcement</b>\n\nSend the announcement you want delivered to all active Noyra user accounts. Text, photos, videos, and documents with captions are supported.\n\nYou will review and confirm before anything is sent. Send /cancel to stop.",
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("user_dashboard:open"),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:broadcast_confirm")
async def reply_admin_broadcast_confirm(call: CallbackQuery):
    broadcast_bot = BlockedUserCleanupBot(call.bot)
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_broadcasts.get(call.from_user.id)
    if not pending:
        await call.answer("This broadcast draft expired. Start again.", show_alert=True)
        return
    _pending_broadcasts.pop(call.from_user.id, None)
    _pending_admin_actions.pop(call.from_user.id, None)
    await call.answer("Broadcast started.")
    recipients = await repository.list_broadcast_recipients()
    broadcast_id = await repository.create_admin_broadcast(
        initiated_by=call.from_user.id,
        source_chat_id=int(pending["chat_id"]),
        source_message_id=int(pending["message_id"]),
        recipient_count=len(recipients),
    )
    delivered = 0
    failed = 0
    tracking_failed = False
    for recipient_id in recipients:
        try:
            copied = await broadcast_bot.copy_message(
                chat_id=int(recipient_id),
                from_chat_id=int(pending["chat_id"]),
                message_id=int(pending["message_id"]),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(style="success",  text="𝕏 Boost", callback_data="xboost:open"),
                        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                    ] if pending.get("x_boost_announcement") else [
                        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                        InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open"),
                    ]
                ]),
            )
            try:
                await repository.record_admin_broadcast_delivery(
                    broadcast_id, int(recipient_id), int(copied.message_id)
                )
                delivered += 1
            except Exception:
                tracking_failed = True
                failed += 1
                logger.exception(
                    "Broadcast delivery tracking failed; stopping to avoid untracked copies: user=%s",
                    recipient_id,
                )
                try:
                    await call.bot.delete_message(
                        chat_id=int(recipient_id), message_id=int(copied.message_id)
                    )
                except Exception:
                    logger.exception("Could not remove untracked broadcast copy for user=%s", recipient_id)
                break
        except Exception:
            failed += 1
            logger.debug("Broadcast delivery failed for user %s", recipient_id, exc_info=True)
        await asyncio.sleep(0.04)
    await repository.finish_admin_broadcast(broadcast_id, delivered, failed)
    await call.message.edit_text(
        "<b>Broadcast Finished</b>\n\n"
        f"Broadcast ID: <code>{broadcast_id}</code>\n"
        f"Recipients: <b>{len(recipients):,}</b>\n"
        f"Delivered &amp; tracked: <b>{delivered:,}</b>\n"
        f"Failed / unreachable: <b>{failed:,}</b>"
        + ("\n\nTracking failed, so the broadcast stopped early." if tracking_failed else ""),
        parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("user_dashboard:open"),
    )


@router.callback_query(F.data == "reply_admin:broadcast_cancel")
async def reply_admin_broadcast_cancel(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_broadcasts.pop(call.from_user.id, None)
    _pending_admin_actions.pop(call.from_user.id, None)
    await call.message.edit_text("Action cancelled.", reply_markup=_back_to_admin_keyboard("user_dashboard:open"))
    await call.answer()


@router.callback_query(F.data == "reply_admin:gift_cancel")
async def reply_admin_gift_cancel(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_credit_gifts.get(call.from_user.id) or {}
    return_route = str(pending.get("return_route") or "user_dashboard:open")
    _pending_credit_gifts.pop(call.from_user.id, None)
    _pending_admin_actions.pop(call.from_user.id, None)
    await call.message.edit_text(
        "Credit action cancelled.",
        reply_markup=_back_to_admin_keyboard(return_route),
    )
    await call.answer()



@router.callback_query(F.data.startswith("reply_admin:user_usage:"))
async def reply_admin_user_usage(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        requested_page = max(0, int(call.data.rsplit(":", 1)[1]))
    except (ValueError, IndexError):
        requested_page = 0
    page_size = 10
    total_users = await repository.count_usage_eligible_users()
    total_pages = max(1, (total_users + page_size - 1) // page_size)
    page = min(requested_page, total_pages - 1)
    rows = await repository.get_user_daily_usage(page=page, page_size=page_size)
    today_total = await repository.get_total_user_replies_today()
    lines = [
        "<b>Accounts Usage Analytics</b>",
        "<i>Per-account unique tweets delivered today · UTC</i>",
        "",
        f"<b>Total accounts:</b> {total_users:,}",
        f"<b>Unique tweets today:</b> {today_total:,}",
        f"<b>Page:</b> {page + 1}/{total_pages}",
        "",
    ]
    if not rows:
        lines.append("No Noyra accounts found.")
    else:
        account_records = []
        for index, row in enumerate(rows, start=(page * page_size) + 1):
            display = str(row.get("display_name") or "Unnamed user").strip()
            username = str(row.get("username") or "").strip()
            username_label = f"@{username}" if username else display
            user_id = str(row.get("user_id") or "N/A")
            replies = int(row.get("replies_today") or 0)
            account_records.append(
                f"<b>{index}. {html.escape(username_label)}</b> · "
                f"Role: <b>{html.escape(str(row.get('role') or 'user').replace('_', ' ').title())}</b> · "
                f"ID: <code>{html.escape(user_id)}</code> · "
                f"Unique Tweets: <b>{replies:,}</b>"
            )
        lines.append("\n\n\n".join(account_records))
    keyboard = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(style="success",  text="Previous", callback_data=f"reply_admin:user_usage:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(style="success",  text="Next", callback_data=f"reply_admin:user_usage:{page + 1}"))
    if nav:
        keyboard.append(nav)
    keyboard.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="reply_admin:status")])
    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
    )
    await call.answer()


@router.callback_query(

    F.data == "reply_admin:analytics"

)

async def reply_admin_analytics(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    stats = (

        await repository.get_reply_bot_analytics()

    )



    active_today = int(

        stats["active_today"]

    )



    replies_today = int(

        stats["replies_today"]

    )



    generating_today = int(
        stats["generators_today"]
    )

    account_tweets_today = int(stats["account_tweets_today"])
    average_today = (
        account_tweets_today / generating_today
        if generating_today
        else 0.0
    )



    text = (

        "Noyra Analytics\n\n"

        "Accounts\n"

        f"Total Accounts: {stats['total_users']:,}\n"

        f"New Accounts Today: {stats['new_users_today']:,}\n"

        f"Active Accounts Today: {stats['active_today']:,}\n"

        f"Active Accounts 7 Days: {stats['active_7d']:,}\n"

        f"Active Accounts 30 Days: {stats['active_30d']:,}\n"

        f"Admins: {stats['total_admins']:,}\n"

        f"Super Admins: {stats['total_super_admins']:,}\n\n"

        "Successful Replies Delivered\n"
        f"Today: {stats['successful_replies_today']:,}\n"
        f"7 Days: {stats['successful_replies_7d']:,}\n"
        f"30 Days: {stats['successful_replies_30d']:,}\n"
        f"All Time: {stats['successful_replies_total']:,}\n\n"
        "Unique Tweets Replied To\n"

        f"Today: {stats['replies_today']:,}\n"

        f"7 Days: {stats['replies_7d']:,}\n"

        f"30 Days: {stats['replies_30d']:,}\n"

        f"All Time: {stats['replies_total']:,}\n\n"

        "Usage\n"

        f"Accounts Generating Today: {stats['generators_today']:,}\n"

        f"Accounts Generating 7 Days: {stats['generators_7d']:,}\n"

        f"Accounts Generating 30 Days: {stats['generators_30d']:,}\n"

        f"Average Unique Tweets / Generating Account Today: {average_today:.1f}"

    )



    await call.message.edit_text(

        text,

        reply_markup=(

            _back_to_admin_keyboard("reply_admin:status")

        ),

    )



    await call.answer()






@router.callback_query(F.data == "reply_admin:beta_limit")
async def reply_admin_beta_limit(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    current_limit = await repository.get_beta_daily_generation_limit()
    _pending_admin_actions[call.from_user.id] = "beta_limit"
    await call.message.edit_text(
        "Free Beta Daily Limit\n\n"
        f"Current limit: {current_limit} successful generations per user per day.\n\n"
        "Send the new limit as a whole number.",
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )
    await call.answer()


@router.callback_query(

    F.data == "reply_admin:manage_admins"

)

async def reply_admin_manage_admins(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions.pop(

        call.from_user.id,

        None,

    )



    await call.message.edit_text(

        "Manage Admins",

        reply_markup=(

            _manage_admins_keyboard()

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:add_admin"

)

async def reply_admin_add_admin_prompt(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions[

        call.from_user.id

    ] = "add"



    await call.message.edit_text(

        "Add Admin\n\n"

        "Send the Telegram ID of the admin you want to add.",

        reply_markup=(

            _back_to_admin_keyboard("reply_admin:manage_admins")

        ),

    )



    await call.answer()





@router.callback_query(

    F.data == "reply_admin:remove_admin"

)

async def reply_admin_remove_admin_prompt(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role != "super_admin":

        await call.answer(

            "Super Admin access is required.",

            show_alert=True,

        )

        return



    _pending_admin_actions[

        call.from_user.id

    ] = "remove"



    await call.message.edit_text(

        "Remove Admin\n\n"

        "Send the Telegram ID of the Noyra admin you want to remove.",

        reply_markup=(

            _back_to_admin_keyboard("reply_admin:manage_admins")

        ),

    )



    await call.answer()





async def _render_admin_home(
    target,
    *,
    role: str,
    welcome_name: str | None = None,
) -> None:
    """Render the original shared admin dashboard for /start and Back navigation."""
    is_super = role == "super_admin"
    panel_text = (
        "<b>Noyra Admin Dashboard</b>\n\n"
        + (
            "Super Admin workspace. Manage operations, accounts and system health from here."
            if is_super
            else "Admin workspace. Manage users, your reply setup and account credits from here."
        )
    )
    body = (
        f"Welcome back, <b>{html.escape(str(welcome_name))}</b>.\n\n{panel_text}"
        if welcome_name
        else panel_text
    )

    if role != "super_admin" and await repository.is_maintenance_mode():
        body += "\n\n<b>UNDER MAINTENANCE</b>\nReply generation is temporarily unavailable."

    if role == "super_admin":
        body = await _user_dashboard_text(
            target.from_user.id,
            _display_name_from_user(target.from_user),
        )
        markup = await _creator_home_keyboard(
            target.from_user.id,
            is_super_admin=True,
        )
    else:
        if role == "admin":
            balances = await repository.get_credit_balances(target.from_user.id)
            body += (
                f"\n\n<b>Credits:</b> {balances['total']:,} available"
                f"\n<b>Daily allowance:</b> {min(int(balances['daily']), int(balances['daily_limit']))}/{balances['daily_limit']} (resets at 00:00 UTC)"
            )

        has_active_subscription = (
            bool(await subscriptions.get_subscription(target.from_user.id))
            if role == "admin" else False
        )
        markup = _admin_panel_keyboard(
            is_super_admin=False,
            has_active_subscription=has_active_subscription,
        )

    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(
                body,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    else:
        await target.answer(
            body,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )




# Owlet reseller API tools. Only configured Super Admin IDs may access these.
def _is_smm_super_admin(telegram_id: int) -> bool:
    return int(telegram_id) in get_settings().super_admin_ids


def _smm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="Wallet Balance", callback_data="smm:balance"),
            InlineKeyboardButton(style="success",  text="Service Catalogue", callback_data="smm:services"),
        ],
        [InlineKeyboardButton(style="success",  text="The Owlet (the-owlet.com) Control", callback_data="theowlet:open")],
        [InlineKeyboardButton(style="success",  text="Really Simple Social Control", callback_data="rss:open")],
        [InlineKeyboardButton(style="success",  text="← Admin Panel", callback_data="reply_admin:home")],
    ])





@router.callback_query(F.data == "smm:config")
async def smm_config_screen(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    body = (
        "<b>SMM API Settings · The Owlet</b>\n\n"
        f"<b>API Key:</b> {'Configured' if owlet_client.configured else 'Not configured'}\n"
        "<b>Storage:</b> Neon runtime config · AES-256-GCM encrypted\n"
        "<b>Endpoint:</b> <code>https://theowlet.com/api/v2</code>\n\n"
        "The API key is never displayed after saving and is not added to Railway Variables.\n"
        "Use Set API Key to securely replace it."
    )
    await call.message.edit_text(
        body, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Set / Replace Owlet API Key", callback_data="smm:key_set")],
            [InlineKeyboardButton(style="success",  text="The Owlet (the-owlet.com) Settings", callback_data="theowlet:config")],
            [InlineKeyboardButton(style="success",  text="Really Simple Social API Settings", callback_data="rss:config")],
            [InlineKeyboardButton(style="success",  text="← System / Bot Status", callback_data="reply_admin:status")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "smm:key_set")
async def smm_key_set_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Send API credentials only in your private chat with Noyra.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "owlet_api_key"
    await call.message.answer(
        "<b>Set Owlet API Key</b>\n\n"
        "Send your API key as the next private message. It will be encrypted in Neon and never shown again.\n"
        "The key will not be added to Railway Variables.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()



@router.callback_query(F.data == "theowlet:config")
async def the_owlet_config_screen(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    body = (
        "<b>SMM API Settings · The Owlet</b>\n\n"
        f"<b>API Key:</b> {'Configured' if the_owlet_client.configured else 'Not configured'}\n"
        "<b>Storage:</b> Neon runtime config · AES-256-GCM encrypted\n"
        "<b>Endpoint:</b> <code>https://the-owlet.com/api/v2</code>\n\n"
        "This is a separate provider from the existing Owlet connection. The key is never displayed after saving."
    )
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success",  text="Set / Replace The Owlet API Key", callback_data="theowlet:key_set")],
        [InlineKeyboardButton(style="success",  text="Wallet Balance", callback_data="theowlet:balance")],
        [InlineKeyboardButton(style="success",  text="Fetch X / Twitter Services", callback_data="theowlet:services")],
            [InlineKeyboardButton(style="success",  text="Fetch X Bookmarks Services", callback_data="theowlet:bookmarks")],
        [InlineKeyboardButton(style="success",  text="← SMM API Settings", callback_data="smm:config")],
    ]))
    await call.answer()


@router.callback_query(F.data == "theowlet:balance")
async def the_owlet_wallet_balance(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Checking The Owlet wallet…")
    try:
        data = await the_owlet_client.balance()
        balance = html.escape(str(data.get("balance", "Unavailable")))
        currency = html.escape(str(data.get("currency", "")))
        body = f"<b>The Owlet Wallet Balance</b>\n\n<b>Balance:</b> {balance} {currency}"
    except TheOwletError as exc:
        body = f"<b>The Owlet API</b>\n\n{html.escape(str(exc))}"
    await call.message.edit_text(
        body,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Refresh Wallet Balance", callback_data="theowlet:balance")],
            [InlineKeyboardButton(style="success",  text="← The Owlet Settings", callback_data="theowlet:config")],
        ]),
    )


@router.callback_query(F.data == "theowlet:key_set")
async def the_owlet_key_set_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Send API credentials only in your private chat with Noyra.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "the_owlet_api_key"
    await call.message.answer(
        "<b>Set The Owlet API Key</b>\n\nSend the API key privately. It will be encrypted in Neon and never shown again.\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data == "theowlet:open")
async def the_owlet_control_open(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.message.edit_text(
        "<b>SMM Control · The Owlet (the-owlet.com)</b>\n\n"
        f"<b>API:</b> {'Configured' if the_owlet_client.configured else 'Not configured'}\n"
        "Browse its service catalogue. No user orders are placed from this control yet.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Wallet Balance", callback_data="theowlet:balance")],
            [InlineKeyboardButton(style="success",  text="Fetch X / Twitter Services", callback_data="theowlet:services")],
            [InlineKeyboardButton(style="success",  text="Fetch X Bookmarks Services", callback_data="theowlet:bookmarks")],
            [InlineKeyboardButton(style="success",  text="Fetch X Likes Services", callback_data="theowlet:likes")],
            [InlineKeyboardButton(style="success",  text="← SMM Control", callback_data="smm:open")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.in_({"theowlet:services", "theowlet:bookmarks", "theowlet:likes"}))
async def the_owlet_services(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Fetching The Owlet catalogue…")
    try:
        # Fetch the full provider catalogue, then display either all X/Twitter services or bookmarks only.
        services = await the_owlet_client.services()
        bookmarks_only = call.data == "theowlet:bookmarks"
        likes_only = call.data == "theowlet:likes"
        x_services = [
            service for service in services
            if (
                re.search(r"\b(?:twitter|tweet|tweets|retweet|retweets|X)\b", str(service.get("name", "")), re.IGNORECASE)
                and (
                    (not bookmarks_only or re.search(r"\bbookmarks?\b", str(service.get("name", "")), re.IGNORECASE))
                    and (not likes_only or re.search(r"\blikes?\b", str(service.get("name", "")), re.IGNORECASE))
                )
            )
        ]
        catalogue_title = (
            "X Bookmarks Services" if bookmarks_only
            else "X Likes Services" if likes_only
            else "X / Twitter Services"
        )
        header = [
            f"The Owlet · {catalogue_title}",
            f"Matched {len(x_services)} services from {len(services)} total provider services.",
            "",
            "ID | Service | Rate | Min–Max",
        ]
        entries = []
        for service in x_services:
            sid = str(service.get("service", "—"))
            name = str(service.get("name", "Unnamed service"))[:100]
            rate = format_rate(service.get("rate"))
            minimum = str(service.get("min", "—"))
            maximum = str(service.get("max", "—"))
            entries.append(f"{sid} | {name} | {rate} | {minimum}–{maximum}")

        # Split long results into Telegram-safe messages; never silently truncate.
        chunks = []
        current = "\n".join(header)
        for entry in entries:
            if len(current) + len(entry) + 2 > 3800:
                chunks.append(current)
                current = f"The Owlet · {catalogue_title} (continued)\n\n" + entry
            else:
                current += "\n" + entry
        if entries:
            chunks.append(current)
        elif services:
            chunks.append(current + ("\nNo X Bookmarks services matched the filter." if bookmarks_only else "\nNo X/Twitter services matched the filter."))
        else:
            chunks.append(current + "\nThe provider returned an empty catalogue.")

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="← The Owlet Control", callback_data="theowlet:open")],
        ])
        await call.message.edit_text(chunks[0], reply_markup=keyboard)
        for chunk in chunks[1:]:
            await call.message.answer(chunk)
    except TheOwletError as exc:
        await call.message.edit_text(f"<b>The Owlet API</b>\n\n{html.escape(str(exc))}", parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="← The Owlet Control", callback_data="theowlet:open")]]))


@router.callback_query(F.data == "rss:config")
async def rss_config_screen(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    body = (
        "<b>SMM API Settings · Really Simple Social</b>\n\n"
        f"<b>API Key:</b> {'Configured' if rss_client.configured else 'Not configured'}\n"
        "<b>Storage:</b> Neon runtime config · AES-256-GCM encrypted\n"
        "<b>Endpoint:</b> <code>https://reallysimplesocial.com/api/v2</code>\n\n"
        "This provider is available only to Super Admins. Its key is never displayed after saving "
        "and is not added to Railway Variables."
    )
    await call.message.edit_text(
        body, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Set / Replace API Key", callback_data="rss:key_set")],
            [InlineKeyboardButton(style="success",  text="← SMM API Settings", callback_data="smm:config")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data == "rss:key_set")
async def rss_key_set_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Send API credentials only in your private chat with Noyra.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "rss_api_key"
    await call.message.answer(
        "<b>Set Really Simple Social API Key</b>\n\n"
        "Send your API key as the next private message. It will be encrypted in Neon and never shown again.\n"
        "The key will not be added to Railway Variables.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()

@router.callback_query(F.data == "smm:open")
async def smm_open(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    body = (
        "<b>SMM Control · Owlet API</b>\n\n"
        f"<b>API:</b> {'Configured' if owlet_client.configured else 'Not configured'}\n"
        "<b>Provider:</b> The Owlet\n\n"
        "Check provider balance or browse services below.\n"
        "Submit an order with:\n<code>/smmorder SERVICE_ID URL QUANTITY</code>\n"
        "Check an order with:\n<code>/smmstatus ORDER_ID</code>\n\n"
        "Orders use the Owlet provider wallet and do not debit Noyra user credits."
    )
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=_smm_keyboard())
    await call.answer()


@router.callback_query(F.data == "smm:balance")
async def smm_balance(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Checking Owlet wallet…")
    try:
        data = await owlet_client.balance()
        balance = html.escape(str(data.get("balance", "Unavailable")))
        currency = html.escape(str(data.get("currency", "")))
        body = f"<b>Owlet Wallet Balance</b>\n\n<b>Balance:</b> {balance} {currency}"
    except OwletError as exc:
        body = f"<b>Owlet API</b>\n\n{html.escape(str(exc))}"
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=_smm_keyboard())


@router.callback_query(F.data == "smm:services")
async def smm_services(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Loading Owlet catalogue…")
    try:
        services = await owlet_client.services()
        lines = ["Owlet Service Catalogue", "", "ID | Service | Rate | Min–Max"]
        for service in services:
            sid = str(service.get("service", "—"))
            name = str(service.get("name", "Unnamed service"))[:90]
            rate = format_rate(service.get("rate"))
            minimum = str(service.get("min", "—"))
            maximum = str(service.get("max", "—"))
            entry = f"{sid} | {name} | {rate} | {minimum}–{maximum}"
            if sum(len(line) + 1 for line in lines) + len(entry) + 2 > 3500:
                lines.append("")
                lines.append(f"Catalogue shortened safely: showing {len(lines) - 3} entries out of {len(services)}. Use /smmservices for the full text list.")
                break
            lines.append(entry)
        await call.message.edit_text("\n".join(lines), reply_markup=_smm_keyboard())
    except OwletError as exc:
        await call.message.edit_text(f"<b>Owlet API</b>\n\n{html.escape(str(exc))}", parse_mode=ParseMode.HTML, reply_markup=_smm_keyboard())


@router.message(Command("smmservices"))
async def smm_services_command(message: Message):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    try:
        services = await owlet_client.services()
        lines = ["Owlet Service Catalogue", ""]
        for service in services[:90]:
            lines.append(f"{service.get('service')} | {service.get('name')} | rate {service.get('rate')} | min {service.get('min')} max {service.get('max')}")
        await message.answer("\n".join(lines)[:3900])
    except OwletError as exc:
        await message.answer(str(exc))


@router.message(Command("smmorder"))
async def smm_order_command(message: Message, command: CommandObject):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    parts = (command.args or "").split()
    if len(parts) != 3:
        await message.answer("Format: /smmorder SERVICE_ID URL QUANTITY")
        return
    service_id, link, quantity_text = parts
    if not service_id.isdigit() or not quantity_text.isdigit():
        await message.answer("Service ID and quantity must be numbers.")
        return
    if not link.startswith(("https://x.com/", "https://twitter.com/")):
        await message.answer("Use a public X/Twitter URL beginning https://x.com/ or https://twitter.com/.")
        return
    try:
        data = await owlet_client.add_order(int(service_id), link, int(quantity_text))
        order_id = data.get("order") if isinstance(data, dict) else None
        if not order_id:
            await message.answer("Unexpected Owlet response: " + html.escape(str(data))[:1000], parse_mode=ParseMode.HTML)
            return
        await message.answer(
            f"<b>Owlet order submitted</b>\n\n<b>Order ID:</b> <code>{html.escape(str(order_id))}</code>\n"
            f"<b>Service:</b> <code>{int(service_id)}</code>\n<b>Quantity:</b> {int(quantity_text)}\n\n"
            f"Check delivery with <code>/smmstatus {html.escape(str(order_id))}</code>",
            parse_mode=ParseMode.HTML,
        )
    except OwletError as exc:
        await message.answer("Owlet order failed: " + html.escape(str(exc)), parse_mode=ParseMode.HTML)


@router.message(Command("smmstatus"))
async def smm_status_command(message: Message, command: CommandObject):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    order_id = (command.args or "").strip()
    if not order_id:
        await message.answer("Format: /smmstatus ORDER_ID")
        return
    try:
        data = await owlet_client.order_status(order_id)
        await message.answer("<b>Owlet Order Status</b>\n\n<code>" + html.escape(json.dumps(data, ensure_ascii=False))[:3500] + "</code>", parse_mode=ParseMode.HTML)
    except OwletError as exc:
        await message.answer("Owlet status failed: " + html.escape(str(exc)), parse_mode=ParseMode.HTML)




def _rss_is_x_service(service: dict) -> bool:
    """Identify X services across common reseller API field-name variations."""
    if not isinstance(service, dict):
        return False

    # Providers do not always use the same schema: some use name/category,
    # others use service_name/category_name/network/platform or nested metadata.
    platform_fields = {
        "platform", "network", "social", "social_network", "category",
        "category_name", "platform_name", "network_name",
    }
    searchable = []
    platform_labels = []

    def collect(value, key=""):
        normalized_key = str(key or "").strip().lower().replace("-", "_").replace(" ", "_")
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                collect(child_value, child_key)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item, key)
        elif value is not None:
            text_value = str(value).strip().lower()
            if text_value:
                searchable.append(text_value)
                if normalized_key in platform_fields or any(
                    token in normalized_key for token in ("platform", "network", "category")
                ):
                    platform_labels.append(text_value)

    collect(service)

    # Twitter/Tweet terminology is definitive wherever it appears in the
    # service metadata. A bare "x" is accepted only in an explicit platform
    # or category field to avoid matching unrelated words/descriptions.
    combined = " ".join(searchable)
    if re.search(r"\b(twitter|tweets?|retweets?|tweet\s+views?)\b", combined):
        return True

    for label in platform_labels:
        if re.search(r"(^|[^a-z0-9])x([^a-z0-9]|$)", label):
            return True
        if "x.com" in label or "twitter.com" in label:
            return True

    return False


def _rss_is_retweet_service(service: dict) -> bool:
    """Identify X retweet/repost services across provider metadata variations."""
    if not isinstance(service, dict) or not _rss_is_x_service(service):
        return False

    searchable = []

    def collect(value):
        if isinstance(value, dict):
            for child_value in value.values():
                collect(child_value)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item)
        elif value is not None:
            searchable.append(str(value).strip().lower())

    collect(service)
    combined = " ".join(value for value in searchable if value)

    # Treat the common X terms as equivalent, but require a whole-word match
    # so unrelated service names/descriptions are not accidentally included.
    return bool(re.search(r"\b(retweets?|reposts?)\b", combined))



def _rss_is_comment_service(service: dict) -> bool:
    """Identify X comment/reply services without matching unrelated X services."""
    if not isinstance(service, dict) or not _rss_is_x_service(service):
        return False

    searchable = []

    def collect(value):
        if isinstance(value, dict):
            for child_value in value.values():
                collect(child_value)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item)
        elif value is not None:
            searchable.append(str(value).strip().lower())

    collect(service)
    combined = " ".join(value for value in searchable if value)
    return bool(re.search(r"\b(?:comments?|replies?)\b", combined))


def _rss_catalogue_diagnostic(services: list) -> str:
    """Compact, secret-free schema sample to help diagnose provider catalogue variants."""
    samples = []
    for item in services[:5]:
        if not isinstance(item, dict):
            samples.append(type(item).__name__)
            continue
        safe = {
            str(key): str(value)[:180]
            for key, value in item.items()
            if not any(secret in str(key).lower() for secret in ("key", "token", "password", "secret"))
            and not isinstance(value, (dict, list))
        }
        samples.append(json.dumps(safe, ensure_ascii=False)[:650])
    return "\n".join(samples)[:2500]


def _rss_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(style="success",  text="Wallet Balance", callback_data="rss:balance"),
            InlineKeyboardButton(style="success",  text="Service Catalogue", callback_data="rss:services"),
        ],
        [InlineKeyboardButton(style="success",  text="X Retweet Services", callback_data="rss:retweets")],
        [InlineKeyboardButton(style="success",  text="X Comments Services", callback_data="rss:comments")],
        [InlineKeyboardButton(style="success",  text="← SMM Control", callback_data="smm:open")],
    ])


@router.callback_query(F.data == "rss:open")
async def rss_open(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    body = (
        "<b>SMM Control · Really Simple Social</b>\n\n"
        f"<b>API:</b> {'Configured' if rss_client.configured else 'Not configured'}\n"
        "<b>Access:</b> Super Admin only\n\n"
        "Check this provider's wallet or browse its service catalogue.\n"
        "Submit an order with:\n<code>/rssorder SERVICE_ID URL QUANTITY</code>\n"
        "Check an order with:\n<code>/rssstatus ORDER_ID</code>\n\n"
        "This provider uses its own wallet and does not debit Noyra user credits."
    )
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=_rss_keyboard())
    await call.answer()


@router.callback_query(F.data == "rss:balance")
async def rss_balance(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Checking provider wallet…")
    try:
        data = await rss_client.balance()
        balance = html.escape(str(data.get("balance", "Unavailable")))
        currency = html.escape(str(data.get("currency", "")))
        body = f"<b>Really Simple Social Wallet Balance</b>\n\n<b>Balance:</b> {balance} {currency}"
    except RssError as exc:
        body = f"<b>Really Simple Social API</b>\n\n{html.escape(str(exc))}"
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=_rss_keyboard())


@router.callback_query(F.data == "rss:retweets")
async def rss_retweet_services(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Loading X retweet services…")
    try:
        all_services = await rss_client.services()
        services = [service for service in all_services if _rss_is_retweet_service(service)]
        lines = [
            "Really Simple Social · X Retweet Services",
            "",
            f"Showing {len(services)} retweet services out of {len(all_services)} total services.",
            "",
            "ID | Service | Rate | Min–Max",
        ]
        if not services:
            lines.extend([
                "",
                "No X retweet/repost matches were found using the provider's current service metadata.",
                "Raw catalogue field sample (secret fields excluded):",
                _rss_catalogue_diagnostic(all_services),
            ])
        for service in services:
            sid = str(service.get("service", "—"))
            name = str(service.get("name", "Unnamed service"))[:90]
            rate = format_rate(service.get("rate"))
            minimum = str(service.get("min", "—"))
            maximum = str(service.get("max", "—"))
            entry = f"{sid} | {name} | {rate} | {minimum}–{maximum}"
            if sum(len(line) + 1 for line in lines) + len(entry) + 2 > 3500:
                lines.append("")
                lines.append(
                    f"Catalogue shortened safely: showing {len(lines) - 3} entries out of {len(services)}."
                )
                break
            lines.append(entry)
        await call.message.edit_text("\n".join(lines), reply_markup=_rss_keyboard())
    except RssError as exc:
        await call.message.edit_text(
            f"<b>Really Simple Social API</b>\n\n{html.escape(str(exc))}",
            parse_mode=ParseMode.HTML, reply_markup=_rss_keyboard(),
        )



@router.callback_query(F.data == "rss:comments")
async def rss_comment_services(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Loading X comment services…")
    try:
        all_services = await rss_client.services()
        services = [service for service in all_services if _rss_is_comment_service(service)]
        lines = [
            "Really Simple Social · X Comment Services",
            "",
            f"Showing {len(services)} comment/reply services out of {len(all_services)} total services.",
            "",
            "ID | Service | Rate | Min–Max",
        ]
        if not services:
            lines.extend([
                "",
                "No X comment/reply matches were found using the provider's current service metadata.",
                "Raw catalogue field sample (secret fields excluded):",
                _rss_catalogue_diagnostic(all_services),
            ])
        for service in services:
            sid = str(service.get("service", "—"))
            name = str(service.get("name", "Unnamed service"))[:90]
            rate = format_rate(service.get("rate"))
            minimum = str(service.get("min", "—"))
            maximum = str(service.get("max", "—"))
            entry = f"{sid} | {name} | {rate} | {minimum}–{maximum}"
            if sum(len(line) + 1 for line in lines) + len(entry) + 2 > 3500:
                lines.extend([
                    "",
                    f"Catalogue shortened safely: showing {len(lines) - 3} entries out of {len(services)}.",
                ])
                break
            lines.append(entry)
        await call.message.edit_text("\n".join(lines), reply_markup=_rss_keyboard())
    except RssError as exc:
        await call.message.edit_text(
            f"<b>Really Simple Social API</b>\n\n{html.escape(str(exc))}",
            parse_mode=ParseMode.HTML, reply_markup=_rss_keyboard(),
        )


@router.callback_query(F.data == "rss:services")
async def rss_services(call: CallbackQuery):
    if not _is_smm_super_admin(call.from_user.id):
        await call.answer("Super Admin access only.", show_alert=True)
        return
    await call.answer("Loading provider catalogue…")
    try:
        all_services = await rss_client.services()
        services = [service for service in all_services if _rss_is_x_service(service)]
        lines = [
            "Really Simple Social · X (Twitter) Services",
            "",
            f"Showing {len(services)} X services out of {len(all_services)} total services.",
            "",
            "ID | Service | Rate | Min–Max",
        ]
        if not services:
            lines.extend([
                "",
                "No X matches were found using the provider's current service metadata.",
                "Raw catalogue field sample (secret fields excluded):",
                _rss_catalogue_diagnostic(all_services),
            ])
        for service in services:
            sid = str(service.get("service", "—"))
            name = str(service.get("name", "Unnamed service"))[:90]
            rate = format_rate(service.get("rate"))
            minimum = str(service.get("min", "—"))
            maximum = str(service.get("max", "—"))
            entry = f"{sid} | {name} | {rate} | {minimum}–{maximum}"
            if sum(len(line) + 1 for line in lines) + len(entry) + 2 > 3500:
                lines.append("")
                lines.append(
                    f"Catalogue shortened safely: showing {len(lines) - 3} entries out of {len(services)}. "
                    "Use /rssservices for the full text list."
                )
                break
            lines.append(entry)
        await call.message.edit_text("\n".join(lines), reply_markup=_rss_keyboard())
    except RssError as exc:
        await call.message.edit_text(
            f"<b>Really Simple Social API</b>\n\n{html.escape(str(exc))}",
            parse_mode=ParseMode.HTML, reply_markup=_rss_keyboard(),
        )


@router.message(Command("rssservices"))
async def rss_services_command(message: Message):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    try:
        all_services = await rss_client.services()
        services = [service for service in all_services if _rss_is_x_service(service)]
        lines = [
            "Really Simple Social · X (Twitter) Services",
            "",
            f"Showing {len(services)} X services out of {len(all_services)} total services.",
            "",
        ]
        if not services:
            lines.extend([
                "No X matches found. Provider catalogue schema sample (secret fields excluded):",
                _rss_catalogue_diagnostic(all_services),
                "",
            ])
        for service in services:
            lines.append(
                f"{service.get('service')} | {service.get('name')} | rate {service.get('rate')} "
                f"| min {service.get('min')} max {service.get('max')}"
            )
        if len(services) > 90:
            lines.append(f"Showing 90 of {len(services)} services.")
        await message.answer("\n".join(lines)[:3900])
    except RssError as exc:
        await message.answer(str(exc))


@router.message(Command("rssorder"))
async def rss_order_command(message: Message, command: CommandObject):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    parts = (command.args or "").split()
    if len(parts) != 3:
        await message.answer("Format: /rssorder SERVICE_ID URL QUANTITY")
        return
    service_id, link, quantity_text = parts
    if not service_id.isdigit() or not quantity_text.isdigit() or int(quantity_text) < 1:
        await message.answer("Service ID and quantity must be positive whole numbers.")
        return
    if not link.startswith(("https://x.com/", "https://twitter.com/")):
        await message.answer("Use a public X/Twitter URL beginning https://x.com/ or https://twitter.com/.")
        return
    try:
        data = await rss_client.add_order(int(service_id), link, int(quantity_text))
        order_id = data.get("order") if isinstance(data, dict) else None
        if not order_id:
            await message.answer(
                "Unexpected provider response: " + html.escape(str(data))[:1000],
                parse_mode=ParseMode.HTML,
            )
            return
        await message.answer(
            "<b>Really Simple Social order submitted</b>\n\n"
            f"<b>Order ID:</b> <code>{html.escape(str(order_id))}</code>\n"
            f"<b>Service:</b> <code>{int(service_id)}</code>\n"
            f"<b>Quantity:</b> {int(quantity_text)}\n\n"
            f"Check delivery with <code>/rssstatus {html.escape(str(order_id))}</code>",
            parse_mode=ParseMode.HTML,
        )
    except RssError as exc:
        await message.answer("Provider order failed: " + html.escape(str(exc)), parse_mode=ParseMode.HTML)


@router.message(Command("rssstatus"))
async def rss_status_command(message: Message, command: CommandObject):
    if not _is_smm_super_admin(message.from_user.id):
        await message.answer("Super Admin access only.")
        return
    order_id = (command.args or "").strip()
    if not order_id:
        await message.answer("Format: /rssstatus ORDER_ID")
        return
    try:
        data = await rss_client.order_status(order_id)
        await message.answer(
            "<b>Really Simple Social Order Status</b>\n\n<code>"
            + html.escape(json.dumps(data, ensure_ascii=False))[:3500] + "</code>",
            parse_mode=ParseMode.HTML,
        )
    except RssError as exc:
        await message.answer("Provider status failed: " + html.escape(str(exc)), parse_mode=ParseMode.HTML)

@router.message(Command("admin"))
async def admin_cmd(message: Message):
    await _remember_user(message.from_user)
    role = await role_for(message.from_user.id)
    if role not in {"admin", "super_admin"}:
        await message.answer("Admin access is required.")
        return
    _pending_admin_actions.pop(message.from_user.id, None)
    await _render_admin_home(message, role=role)


@router.callback_query(F.data == "reply_admin:home")
async def reply_admin_home(call: CallbackQuery):
    role = await role_for(call.from_user.id)
    if role not in {"admin", "super_admin"}:
        await call.answer("Admin access is required.", show_alert=True)
        return
    _pending_admin_actions.pop(call.from_user.id, None)
    await _remember_user(call.from_user)
    await _render_admin_home(call, role=role)
    await call.answer()


async def _resolve_admin_identity(bot, telegram_id: int) -> tuple[str, str | None]:
    profile = await repository.get_telegram_profile(telegram_id)
    if profile:
        display_name = str(profile.get("display_name") or "").strip()
        username = str(profile.get("username") or "").strip() or None
        if display_name:
            return display_name, username

    try:
        chat = await bot.get_chat(telegram_id)
        display_name = (
            getattr(chat, "full_name", None)
            or getattr(chat, "first_name", None)
            or str(telegram_id)
        )
        username = getattr(chat, "username", None)
        return str(display_name), username
    except Exception:
        logger.debug("Could not resolve admin identity for %s", telegram_id, exc_info=True)
        return str(telegram_id), None


async def _admin_list_text(bot) -> str:
    settings = get_settings()
    records = await repository.list_reply_admin_records()
    by_id = {
        int(row["telegram_id"]): dict(row)
        for row in records
    }

    for telegram_id in settings.super_admin_ids:
        admin_id = int(telegram_id)
        row = by_id.get(admin_id, {})
        row.update({
            "telegram_id": admin_id,
            "role": "super_admin",
            "source": "config",
        })
        by_id[admin_id] = row

    if not by_id:
        return "Admin List\n\nNo admins found."

    super_rows = []
    admin_rows = []
    for telegram_id, row in sorted(by_id.items()):
        display_name = str(row.get("display_name") or "").strip()
        username = str(row.get("username") or "").strip()
        if not display_name:
            display_name, fetched_username = await _resolve_admin_identity(bot, telegram_id)
            username = username or fetched_username or ""

        safe_name = html.escape(display_name or str(telegram_id))
        username_line = f"\nUsername: @{html.escape(username)}" if username else ""
        entry = f"{safe_name}\nID: <code>{telegram_id}</code>{username_line}"

        if row.get("role") == "super_admin":
            super_rows.append(entry)
        else:
            admin_rows.append(entry)

    sections = ["Admin List"]
    if super_rows:
        sections.append("Super Admins\n\n" + "\n\n".join(super_rows))
    if admin_rows:
        sections.append("Admins\n\n" + "\n\n".join(admin_rows))
    return "\n\n".join(sections)


@router.callback_query(

    F.data == "reply_admin:view_admins"

)

async def reply_admin_view_admins(call: CallbackQuery):
    settings = get_settings()
    if int(call.from_user.id) not in settings.super_admin_ids:
        await call.answer(
            "Super Admin access is required.",
            show_alert=True,
        )
        return

    try:
        text = await _admin_list_text(call.bot)
        if not text.strip():
            text = "Admin List\n\nNo admins found."

        if not call.message:
            await call.answer(
                "Unable to display the admin list here.",
                show_alert=True,
            )
            return

        await call.message.answer(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(style="success", 
                        text="← Back",
                        callback_data="reply_admin:manage_admins",
                    )
                ]]
            ),
        )
        await call.answer()
    except Exception:
        logger.exception(
            "[ADMIN_LIST] Failed to load admin list for Telegram ID %s",
            call.from_user.id,
        )
        await call.answer(
            "Couldn't load admins. The error has been logged.",
            show_alert=True,
        )


@router.message(Command("invite", ignore_case=True))
async def raid_reader_invite_command(message: Message):
    if await role_for(message.from_user.id) != "super_admin":
        await message.answer("Super Admin access is required.")
        return
    if message.chat.type != "private":
        await message.answer("Use /invite in your private Noyra chat so invitation links stay private.")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        await message.answer("Usage: <code>/invite TelegramUserID</code>", parse_mode=ParseMode.HTML)
        return
    target_id = int(parts[1].strip())
    if target_id <= 0:
        await message.answer("Send a valid Telegram user ID.")
        return
    target = await repository.find_user_account(str(target_id))
    if not target or int(target.get("telegram_id") or 0) != target_id:
        await message.answer("That Telegram ID is not registered as a Noyra account yet. Ask them to open Noyra once, then send the invite.")
        return
    bot_identity = await message.bot.get_me()
    if not bot_identity.username:
        await message.answer("Noyra's invite link is temporarily unavailable.")
        return
    token = uuid.uuid4().hex
    await repository.create_raid_reader_invite(
        token=token, invited_telegram_id=target_id, invited_by=int(message.from_user.id),
    )
    link = f"https://t.me/{bot_identity.username}?start=reader_{token}"
    try:
        await message.bot.send_message(
            target_id,
            "You have been invited to connect your own Telegram Raid Reader to Noyra.\n\n"
            "Open the secure invitation below and link your own Telegram account. "
            "Your reader will belong to your Telegram account, and generated replies will use your persona, role, limits, and credits.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Connect my Reader", url=link)
            ]]),
        )
        await message.answer(f"Reader invitation sent to <code>{target_id}</code>. It expires in 24 hours.", parse_mode=ParseMode.HTML)
    except Exception:
        await message.answer(
            f"I couldn't message <code>{target_id}</code>. They must open Noyra first. "
            f"Share this one-time link with them:\n<code>{html.escape(link)}</code>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def _reader_management_view():
    accounts = await repository.list_raid_reader_accounts()
    enabled_count = sum(1 for item in accounts if item.get("enabled"))
    lines = [
        "<b>Reader Management</b>", "",
        f"<b>Encryption:</b> {'Ready' if reader_credentials_ready() else 'Not configured'}",
        f"<b>Accounts:</b> {len(accounts)} / 10",
        f"<b>Enabled:</b> {enabled_count}",
        "<b>Mode:</b> Multiple accounts can read simultaneously", "",
    ]
    if accounts:
        for item in accounts:
            state = "ON" if item.get("enabled") else "OFF"
            status = str(item.get("status") or "disconnected").replace("_", " ").title()
            lines.append(f"<b>{html.escape(str(item.get('label') or 'Telegram account'))}</b> · {state} · {html.escape(status)} · Owner TG: <code>{html.escape(str(item.get('owner_telegram_id') or 'Unassigned'))}</code>")
            if item.get("last_error"):
                lines.append(f"<i>{html.escape(str(item['last_error'])[:160])}</i>")
    else:
        lines.append("No Telegram accounts connected yet.")
    tracked_sources = await raid_reader.get_tracked_source_settings()
    lines.extend(["", "<b>Tracked Groups / Topics</b>"])
    for source in tracked_sources:
        topic_text = "All topics" if not source["topics"] else "Topics: " + ", ".join(str(x) for x in source["topics"])
        lines.append(f"Group <code>{source['chat_id']}</code> · {html.escape(topic_text)}")
    if not tracked_sources:
        lines.append("No tracked groups configured.")
    lines.extend(["", "Empty topic list means the whole group is monitored.", "", "Enabled reader accounts forward matching X links to Noyra. Nothing is posted to X automatically.", "", "Invite a team member to link their own reader with:", "<code>/invite TelegramUserID</code>"])
    rows = []
    for item in accounts:
        account_id = int(item["id"])
        label = str(item.get("label") or "Account")[:20]
        rows.append([
            InlineKeyboardButton(style="success",  text=f"{'Turn Off' if item.get('enabled') else 'Turn On'} · {label}", callback_data=f"raid_reader:toggle:{account_id}"),
            InlineKeyboardButton(style="success",  text="Assign Owner", callback_data=f"raid_reader:assign:{account_id}"),
            InlineKeyboardButton(style="success",  text="Remove", callback_data=f"raid_reader:remove:{account_id}"),
        ])
    rows.extend([[InlineKeyboardButton(style="success",  text="Tracked Group Settings", callback_data="raid_reader:sources")], [InlineKeyboardButton(style="success",  text="Add Group", callback_data="raid_reader:source_add"), InlineKeyboardButton(style="success",  text="Set Topic Filter", callback_data="raid_reader:source_topics")], [InlineKeyboardButton(style="success",  text="Remove Group", callback_data="raid_reader:source_remove")], [InlineKeyboardButton(style="success",  text="← Back to System / Bot Status", callback_data="reply_admin:status")]])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_reader_management(target):
    body, markup = await _reader_management_view()
    await target.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=markup)


@router.callback_query(F.data == "reply_admin:reader_toggle")
@router.callback_query(F.data == "reply_admin:reader_manage")
async def reply_admin_reader_manage(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await _show_reader_management(call.message)
    await call.answer()


@router.callback_query(F.data == "raid_reader:sources")
async def raid_reader_sources_view(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await _show_reader_management(call.message)
    await call.answer()

@router.callback_query(F.data == "raid_reader:source_add")
async def raid_reader_source_add(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_reader_logins[int(call.from_user.id)] = {"stage": "source_add_group"}
    await call.message.edit_text("<b>Add Tracked Group</b>\n\nSend the Telegram group/channel ID (usually starts with <code>-100</code>).\nThis monitors all topics until you set a topic filter. Send /cancel to stop.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]))
    await call.answer()

@router.callback_query(F.data == "raid_reader:source_topics")
async def raid_reader_source_topics(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_reader_logins[int(call.from_user.id)] = {"stage": "source_topics_group"}
    await call.message.edit_text("<b>Set Topic Filter</b>\n\nSend the tracked group ID first, then comma-separated forum topic/thread IDs. Send <code>ALL</code> to monitor the whole group. Send /cancel to stop.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]))
    await call.answer()

@router.callback_query(F.data == "raid_reader:source_remove")
async def raid_reader_source_remove(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    _pending_reader_logins[int(call.from_user.id)] = {"stage": "source_remove_group"}
    await call.message.edit_text("<b>Remove Tracked Group</b>\n\nSend the group ID to remove it, or /cancel.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]))
    await call.answer()


@router.callback_query(F.data == "raid_reader:add")
async def raid_reader_add_start(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.answer("Direct reader linking is disabled. Use /invite TelegramUserID so the owner can link their own account.", show_alert=True)


async def _start_reader_add_flow(call: CallbackQuery, mode: str) -> None:
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    await call.answer("Direct reader linking is disabled. Invite the account owner with /invite TelegramUserID.", show_alert=True)


@router.callback_query(F.data == "raid_reader:self_phone")
async def raid_reader_self_phone(call: CallbackQuery):
    pending = _pending_reader_logins.get(int(call.from_user.id))
    if not pending or not pending.get("invited") or pending.get("stage") != "choose_mode" or call.message.chat.type != "private":
        await call.answer("This invitation is no longer active.", show_alert=True)
        return
    pending.update({"stage": "label", "mode": "phone"})
    await call.message.edit_text(
        "<b>Connect your Telegram Reader</b>\n\nSend a private label for this account, such as <code>Main</code> or <code>Alt 1</code>.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]),
    )
    await call.answer()


@router.callback_query(F.data == "raid_reader:self_qr")
async def raid_reader_self_qr(call: CallbackQuery):
    pending = _pending_reader_logins.get(int(call.from_user.id))
    if not pending or not pending.get("invited") or pending.get("stage") != "choose_mode" or call.message.chat.type != "private":
        await call.answer("This invitation is no longer active.", show_alert=True)
        return
    pending.update({"stage": "label", "mode": "qr"})
    await call.message.edit_text(
        "<b>Connect your Telegram Reader</b>\n\nSend a private label for this account, such as <code>Main</code> or <code>Alt 1</code>.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]),
    )
    await call.answer()


@router.callback_query(F.data == "raid_reader:add_phone")
async def raid_reader_add_phone(call: CallbackQuery):
    await _start_reader_add_flow(call, "phone")


@router.callback_query(F.data == "raid_reader:add_qr")
async def raid_reader_add_qr(call: CallbackQuery):
    await _start_reader_add_flow(call, "qr")


@router.callback_query(F.data == "raid_reader:cancel")
async def raid_reader_cancel(call: CallbackQuery):
    pending = _pending_reader_logins.get(int(call.from_user.id))
    if await role_for(call.from_user.id) != "super_admin" and not (pending and pending.get("invited")):
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    pending = _pending_reader_logins.pop(call.from_user.id, None)
    if pending:
        task = pending.get("qr_task")
        if task and not task.done():
            task.cancel()
        await cancel_reader_login(pending.get("login"))
        await cancel_reader_qr_login(pending.get("qr_login"))
    if pending and pending.get("invited"):
        if getattr(call.message, "photo", None):
            try:
                await call.message.delete()
            except Exception:
                pass
            await call.message.answer("Reader authorization cancelled. Ask the Super Admin for a new invitation when you're ready.")
        else:
            await call.message.edit_text("Reader authorization cancelled. Ask the Super Admin for a new invitation when you're ready.")
    elif getattr(call.message, "photo", None):
        try:
            await call.message.delete()
        except Exception:
            pass
        body, markup = await _reader_management_view()
        await call.message.answer(body, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await _show_reader_management(call.message)
    await call.answer("Authorization cancelled.")


@router.callback_query(F.data.startswith("raid_reader:assign:"))
async def raid_reader_assign_owner(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        account_id = int(call.data.rsplit(":", 1)[-1])
        account = await repository.get_raid_reader_account(account_id)
        if not account:
            raise ValueError
    except Exception:
        await call.answer("Reader account not found.", show_alert=True)
        return
    _pending_reader_logins[int(call.from_user.id)] = {"stage": "owner_assign", "account_id": account_id}
    await call.message.edit_text(
        "<b>Assign Reader Owner</b>\n\nReader: <b>" + html.escape(str(account.get("label") or "Telegram account")) + "</b>\nCurrent owner Telegram ID: <code>" + html.escape(str(account.get("owner_telegram_id") or "Unassigned")) + "</code>\n\nSend the Noyra User ID, Telegram ID, or username of the account that should receive future generated replies and pay any credit cost.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")]]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("raid_reader:toggle:"))
async def raid_reader_toggle_account(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        account_id = int(call.data.rsplit(":", 1)[-1])
        account = await repository.get_raid_reader_account(account_id)
        if not account:
            raise ValueError
        await repository.set_raid_reader_account_enabled(account_id, not bool(account["enabled"]))
    except Exception:
        await call.answer("Could not update that account.", show_alert=True)
        return
    await _show_reader_management(call.message)
    await call.answer("Reader setting updated.")


@router.callback_query(F.data.startswith("raid_reader:remove:"))
async def raid_reader_remove_prompt(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        account_id = int(call.data.rsplit(":", 1)[-1])
        account = await repository.get_raid_reader_account(account_id)
        if not account:
            raise ValueError
    except Exception:
        await call.answer("Account not found.", show_alert=True)
        return
    await call.message.edit_text(
        f"Remove <b>{html.escape(str(account.get('label') or 'this account'))}</b>? Its saved session will be deleted from Noyra.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Confirm Remove", callback_data=f"raid_reader:remove_confirm:{account_id}")],
            [InlineKeyboardButton(style="success",  text="Cancel", callback_data="reply_admin:reader_manage")],
        ]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("raid_reader:remove_confirm:"))
async def raid_reader_remove_confirm(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    try:
        account_id = int(call.data.rsplit(":", 1)[-1])
        await repository.set_raid_reader_account_enabled(account_id, False)
        removed = await repository.delete_raid_reader_account(account_id)
    except Exception:
        removed = False
    await _show_reader_management(call.message)
    await call.answer("Account removed." if removed else "Account could not be removed.", show_alert=not removed)


async def _wait_for_reader_qr_login(admin_id: int, bot, chat_id: int, login) -> None:
    try:
        account_id = await wait_reader_qr_login(login)
    except ReaderPasswordRequired:
        pending = _pending_reader_logins.get(admin_id)
        if pending and pending.get("qr_login") is login:
            pending["stage"] = "qr_password"
            await bot.send_message(chat_id, "Telegram approved the QR scan and requires your two-step verification password. Send it here, or /cancel.")
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Telegram reader QR authorization failed: %s", type(exc).__name__)
        pending = _pending_reader_logins.get(admin_id)
        if pending and pending.get("qr_login") is login:
            _pending_reader_logins.pop(admin_id, None)
            await cancel_reader_qr_login(login)
            await bot.send_message(chat_id, "QR authorization expired or failed. Start QR Code Login again from Reader Management.")
        return
    pending = _pending_reader_logins.get(admin_id)
    if pending and pending.get("qr_login") is login:
        _pending_reader_logins.pop(admin_id, None)
        await bot.send_message(
            chat_id,
            f"Telegram account connected successfully using QR login. Account ID: <code>{account_id}</code>",
            parse_mode=ParseMode.HTML,
        )



async def _handle_reader_management_message(message: Message) -> bool:
    admin_id = int(message.from_user.id)
    pending = _pending_reader_logins.get(admin_id)
    if not pending:
        return False
    if (await role_for(admin_id) != "super_admin" and not pending.get("invited")) or message.chat.type != "private":
        _pending_reader_logins.pop(admin_id, None)
        task = pending.get("qr_task")
        if task and not task.done():
            task.cancel()
        await cancel_reader_login(pending.get("login"))
        await cancel_reader_qr_login(pending.get("qr_login"))
        await message.answer("Reader authorization is available only in the invited user's private Noyra chat.")
        return True
    raw = (message.text or "").strip()

    stage = pending.get("stage")
    if stage in {"source_add_group", "source_topics_group", "source_remove_group"}:
        if not raw.lstrip("-").isdigit() or int(raw) == 0:
            await message.answer("Send a valid Telegram group/channel ID, or /cancel.")
            return True
        group_id = int(raw)
        pending["source_group_id"] = group_id
        if stage == "source_add_group":
            sources = await raid_reader.get_tracked_source_settings()
            if any(int(item["chat_id"]) == group_id for item in sources):
                _pending_reader_logins.pop(admin_id, None)
                await message.answer("That group is already tracked.", reply_markup=_back_to_admin_keyboard("reply_admin:reader_manage"))
                return True
            sources.append({"chat_id": group_id, "topics": []})
            await raid_reader.save_tracked_source_settings(sources)
            _pending_reader_logins.pop(admin_id, None)
            await message.answer(f"Group <code>{group_id}</code> added. All topics are enabled.", parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:reader_manage"))
            return True
        if stage == "source_remove_group":
            sources = await raid_reader.get_tracked_source_settings()
            updated = [item for item in sources if int(item["chat_id"]) != group_id]
            if len(updated) == len(sources):
                await message.answer("That group is not tracked. Send another ID or /cancel.")
                return True
            await raid_reader.save_tracked_source_settings(updated)
            _pending_reader_logins.pop(admin_id, None)
            await message.answer(f"Group <code>{group_id}</code> removed.", parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:reader_manage"))
            return True
        pending["stage"] = "source_topics_values"
        await message.answer(f"Group <code>{group_id}</code> selected. Send topic IDs separated by commas, or <code>ALL</code>.", parse_mode=ParseMode.HTML)
        return True
    if stage == "source_topics_values":
        group_id = int(pending["source_group_id"])
        if raw.upper() == "ALL":
            topics = []
        else:
            parts = [part.strip() for part in raw.split(",") if part.strip()]
            if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
                await message.answer("Send positive topic IDs separated by commas, or ALL.")
                return True
            topics = sorted(set(int(part) for part in parts))
        sources = await raid_reader.get_tracked_source_settings()
        target = next((item for item in sources if int(item["chat_id"]) == group_id), None)
        if not target:
            await message.answer("That group is not tracked. Add it first.")
            _pending_reader_logins.pop(admin_id, None)
            return True
        target["topics"] = topics
        await raid_reader.save_tracked_source_settings(sources)
        _pending_reader_logins.pop(admin_id, None)
        label = "All topics" if not topics else ", ".join(str(x) for x in topics)
        await message.answer(f"Saved filter for <code>{group_id}</code>: <b>{html.escape(label)}</b>.", parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:reader_manage"))
        return True

    if raw.lower() == "/cancel":
        _pending_reader_logins.pop(admin_id, None)
        task = pending.get("qr_task")
        if task and not task.done():
            task.cancel()
        await cancel_reader_login(pending.get("login"))
        await cancel_reader_qr_login(pending.get("qr_login"))
        await message.answer("Telegram account authorization cancelled.")
        return True

    async def delete_sensitive():
        try:
            await message.delete()
        except Exception:
            pass

    stage = pending.get("stage")
    if stage == "choose_mode":
        await message.answer("Choose Phone Number Login or QR Code Login using the buttons above.")
        return True
    if stage == "owner":
        owner = await repository.find_user_account(raw)
        if not owner or str(owner.get("role") or "user").lower() not in {"user", "admin", "super_admin"}:
            await message.answer("No eligible Noyra account matched that identifier. Send a valid Noyra User ID, Telegram ID, or username, or /cancel.")
            return True
        pending["owner_telegram_id"] = int(owner["telegram_id"])
        pending["owner_display"] = str(owner.get("display_name") or owner.get("username") or owner["telegram_id"])
        pending["stage"] = "label"
        await message.answer("Reader owner set to <b>" + html.escape(pending["owner_display"]) + "</b> (Telegram ID <code>" + str(pending["owner_telegram_id"]) + "</code>).\n\nNow send a private reader label, for example <code>Main</code> or <code>Alt 1</code>.", parse_mode=ParseMode.HTML)
        return True
    if stage == "owner_assign":
        owner = await repository.find_user_account(raw)
        if not owner or str(owner.get("role") or "user").lower() not in {"user", "admin", "super_admin"}:
            await message.answer("No eligible Noyra account matched that identifier. Try a Noyra User ID, Telegram ID, or username, or /cancel.")
            return True
        await repository.set_raid_reader_account_owner(int(pending["account_id"]), int(owner["telegram_id"]))
        _pending_reader_logins.pop(admin_id, None)
        await message.answer("Reader owner assigned to <b>" + html.escape(str(owner.get("display_name") or owner.get("username") or owner["telegram_id"])) + "</b>. Future reader links use that account’s persona, role, limits, and credits.", parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard("reply_admin:reader_manage"))
        return True
    if stage == "label":
        pending["label"] = raw[:48] or "Telegram account"
        pending["stage"] = "api_id"
        await message.answer("Send the numeric Telegram API ID from my.telegram.org.")
        return True
    if stage == "api_id":
        if not raw.isdigit() or int(raw) <= 0:
            await message.answer("Invalid API ID. Send the numeric API ID or /cancel.")
            return True
        pending["api_id"] = raw
        pending["stage"] = "api_hash"
        await message.answer("Send the Telegram API Hash. Noyra will encrypt it before saving.")
        return True
    if stage == "api_hash":
        if len(raw) < 16 or raw == "0":
            await delete_sensitive()
            await message.answer("That API Hash doesn't look valid. Try again or /cancel.")
            return True
        pending["api_hash"] = raw
        await delete_sensitive()
        if pending.get("mode") == "qr":
            try:
                qr_login = await begin_reader_qr_login(
                    label=pending.get("label") or "Telegram account",
                    api_id=pending.get("api_id") or "",
                    api_hash=pending.get("api_hash") or "",
                    owner_telegram_id=int(pending.get('owner_telegram_id') or admin_id),
                )
                pending["qr_login"] = qr_login
                pending["stage"] = "qr_wait"
                import qrcode
                qr_image = qrcode.make(qr_login.qr_login.url)
                qr_buffer = io.BytesIO()
                qr_image.save(qr_buffer, format="PNG")
                qr_buffer.seek(0)
                pending["qr_task"] = asyncio.create_task(
                    _wait_for_reader_qr_login(admin_id, message.bot, message.chat.id, qr_login)
                )
                await message.answer_photo(
                    BufferedInputFile(qr_buffer.getvalue(), filename="telegram-login-qr.png"),
                    caption=(
                        "Scan this QR using an already logged-in Telegram app: "
                        "Settings → Devices → Link Desktop Device.\n\n"
                        "Keep this QR private; it grants access to the account. "
                        "It expires quickly. If it expires, cancel and generate a new one."
                    ),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Cancel", callback_data="raid_reader:cancel")
                    ]]),
                )
            except Exception as exc:
                _pending_reader_logins.pop(admin_id, None)
                await cancel_reader_qr_login(pending.get("qr_login"))
                logger.warning("Telegram reader QR setup failed: %s", type(exc).__name__)
                await message.answer("Could not create the Telegram QR login. Check the API credentials and try again.")
            return True
        pending["stage"] = "phone"
        await message.answer("Send the account phone number with country code, starting with +.")
        return True
    if stage == "phone":
        await delete_sensitive()
        try:
            login = await begin_reader_login(
                label=pending.get("label") or "Telegram account",
                phone=raw, api_id=pending.get("api_id") or "",
                api_hash=pending.get("api_hash") or "",
                owner_telegram_id=int(pending.get('owner_telegram_id') or admin_id),
            )
            pending["login"] = login
            pending["stage"] = "code"
            delivery_hint = html.escape(str(getattr(login, "delivery_hint", "Telegram-selected delivery method")))
            await message.answer(
                "Telegram accepted the login-code request.\n\n"
                f"<b>Delivery method:</b> {delivery_hint}\n\n"
                "Check the indicated destination before requesting another code. "
                "If no code arrives, wait before retrying to avoid Telegram login limits. "
                "Enter the code here only when it arrives; Noyra will delete your message best-effort.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            _pending_reader_logins.pop(admin_id, None)
            await cancel_reader_login(pending.get("login"))
            await message.answer("Could not start Telegram authorization. Check the API credentials and phone number, then try again. " + f"({type(exc).__name__})")
        return True
    if stage == "code":
        await delete_sensitive()
        login = pending.get("login")
        if not login:
            _pending_reader_logins.pop(admin_id, None)
            await message.answer("Authorization expired. Start Add Telegram Account again.")
            return True
        try:
            account_id = await finish_reader_login(login, code=raw)
        except ReaderPasswordRequired:
            pending["stage"] = "password"
            await message.answer("This account has two-step verification enabled. Enter its Telegram 2FA password.")
            return True
        except Exception as exc:
            logger.warning("Telegram reader code authorization failed: %s", type(exc).__name__)
            await message.answer("Telegram did not accept that code or the login expired. Send the latest code again, or /cancel.")
            return True
        _pending_reader_logins.pop(admin_id, None)
        await message.answer(f"Telegram account connected successfully. Account ID: <code>{account_id}</code>", parse_mode=ParseMode.HTML)
        return True
    if stage == "qr_password":
        await delete_sensitive()
        try:
            account_id = await finish_reader_qr_login(pending.get("qr_login"), password=raw)
        except Exception as exc:
            logger.warning("Telegram reader QR 2FA authorization failed: %s", type(exc).__name__)
            await message.answer("Telegram could not verify that password. Try again or /cancel.")
            return True
        _pending_reader_logins.pop(admin_id, None)
        await message.answer(
            f"Telegram account connected successfully using QR login. Account ID: <code>{account_id}</code>",
            parse_mode=ParseMode.HTML,
        )
        return True
    if stage == "qr_wait":
        await message.answer("Noyra is waiting for you to approve the QR scan. Send /cancel to stop.")
        return True
    if stage == "password":
        await delete_sensitive()
        try:
            account_id = await finish_reader_login(pending.get("login"), password=raw)
        except Exception as exc:
            logger.warning("Telegram reader 2FA authorization failed: %s", type(exc).__name__)
            await message.answer("Telegram could not verify that password. Try again or /cancel.")
            return True
        _pending_reader_logins.pop(admin_id, None)
        await message.answer(f"Telegram account connected successfully. Account ID: <code>{account_id}</code>", parse_mode=ParseMode.HTML)
        return True
    _pending_reader_logins.pop(admin_id, None)
    await cancel_reader_login(pending.get("login"))
    await message.answer("Authorization expired. Start Add Telegram Account again.")
    return True


@router.callback_query(F.data.startswith("reply_admin:api_key:"))
async def reply_admin_provider_api_key(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Send API credentials only in your private chat with Noyra.", show_alert=True)
        return
    provider = call.data.rsplit(":", 1)[-1]
    providers = {
        "deepseek": ("deepseek_api_key", "DeepSeek"),
        "socialdata": ("socialdata_api_key", "SocialData"),
        "twitterapis": ("twitterapis_api_key", "TwitterAPIs.com"),
        "coingecko": ("coingecko_api_key", "CoinGecko"),
    }
    if provider not in providers:
        await call.answer("Unknown API provider.", show_alert=True)
        return
    action, label = providers[provider]
    _pending_admin_actions[int(call.from_user.id)] = action
    await call.message.answer(
        f"<b>{label} API Key</b>\n\nSend the new API key in this private chat. It will be encrypted in Noyra's shared database, and your input message will be deleted.\n\nSend /cancel to stop.",
        parse_mode=ParseMode.HTML,
    )
    await call.answer()


@router.callback_query(F.data.startswith("xprovider:"))
async def x_provider_account_controls(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    parts = (call.data or "").split(":")
    if len(parts) != 3 or parts[1] not in {"socialdata", "twitterapis"}:
        await call.answer("Unknown provider action.", show_alert=True)
        return
    provider_key, action = parts[1], parts[2]
    if provider_key == "socialdata":
        label = "SocialData"
        client = SocialDataProvider()
        endpoint = "GET https://api.socialdata.tools/user/balance"
        pending_action = "socialdata_api_key"
    else:
        label = "TwitterAPIs.com"
        client = TwitterAPIsProvider()
        endpoint = "GET https://api.twitterapis.com/account/me"
        pending_action = "twitterapis_api_key"
    api_key_ready = client.configured
    if action == "open":
        body = (
            f"<b>{label} API Settings</b>\n\n"
            f"<b>API Key:</b> {'Configured' if api_key_ready else 'Not configured'}\n"
            "<b>Storage:</b> Neon runtime config · AES-256-GCM encrypted\n"
            f"<b>Balance endpoint:</b> <code>{endpoint}</code>\n\n"
            "The API key is never displayed after saving."
        )
        await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Set / Update API Key", callback_data=f"xprovider:{provider_key}:key")],
            [InlineKeyboardButton(style="success",  text="Check Balance", callback_data=f"xprovider:{provider_key}:balance")],
            [InlineKeyboardButton(style="success",  text="← System / Bot Status", callback_data="reply_admin:status")],
        ]))
        await call.answer()
        return
    if action == "key":
        if call.message.chat.type != "private":
            await call.answer("Send API credentials only in your private chat with Noyra.", show_alert=True)
            return
        _pending_admin_actions[int(call.from_user.id)] = pending_action
        await call.message.answer(
            f"<b>Set / Update {label} API Key</b>\n\n"
            "Send the API key in this private chat. Noyra will encrypt it in Neon and delete your input message.\n\n"
            "Send /cancel to stop.", parse_mode=ParseMode.HTML,
        )
        await call.answer()
        return
    if action == "balance":
        if not api_key_ready:
            await call.answer("Set the API key first.", show_alert=True)
            return
        await call.answer("Checking provider balance…")
        try:
            data = await client.balance()
            balance = Decimal(str(data["balance"]))
            balance_text = "$" + (f"{balance:,.4f}" if balance < Decimal("1") else f"{balance:,.2f}")
            lines = [f"<b>{label} Balance</b>", "", f"<b>Available:</b> <code>{balance_text}</code>"]
            if data.get("credits_used") is not None:
                used_text = "$" + f"{Decimal(str(data['credits_used'])):,.4f}"
                lines.append(f"<b>Credits used:</b> <code>{used_text}</code>")
            if data.get("total_requests") is not None:
                lines.append(f"<b>Total requests:</b> <code>{int(data['total_requests']):,}</code>")
            lines.extend(["", "<i>Balance retrieved directly from the provider account.</i>"])
            body = "\n".join(lines)
        except Exception as exc:
            logger.warning("[X_PROVIDER_BALANCE] %s check failed: %s", label, exc)
            body = f"<b>{label} Balance Check Failed</b>\n\n{html.escape(str(exc)[:500])}"
        await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(style="success",  text="Refresh Balance", callback_data=f"xprovider:{provider_key}:balance")],
            [InlineKeyboardButton(style="success",  text="← Provider Settings", callback_data=f"xprovider:{provider_key}:open")],
        ]))
        return
    await call.answer("Unknown provider action.", show_alert=True)


def _worker_control_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


async def _show_worker_controls(call: CallbackQuery) -> None:
    services = ["noyraai", "noyraai2", "noyraai3", "noyraai4", "noyraai5"]
    labels = {
        "noyraai": "NoyraAI · Main bot",
        "noyraai2": "NoyraAI2",
        "noyraai3": "NoyraAI3",
        "noyraai4": "NoyraAI4",
        "noyraai5": "NoyraAI5",
    }
    lines = [
        "<b>Worker Controls · Neon</b>",
        "",
        "Worker switches are saved encrypted in Neon; current replica assignments are shown below.",
        "Changes to secondary worker processes apply after that service restarts.",
        "",
    ]
    rows = []
    for service in services:
        if service == "noyraai":
            gas_enabled = await secure_config.get_service_runtime_setting(
                service, "GAS_WORKER_ENABLED", False
            )
            lines.append(
                f"<b>{labels[service]}</b>\n"
                f"Gas purchase/deposit access: {'● ON' if _worker_control_bool(gas_enabled) else '○ OFF'}"
            )
            rows.append([InlineKeyboardButton(
                style="success",
                text=f"Gas Access {'ON' if _worker_control_bool(gas_enabled) else 'OFF'}",
                callback_data=f"reply_admin:worker_toggle:{service}:gw",
            )])
            continue

        workers_enabled = await secure_config.get_service_runtime_setting(
            service, "NOYRA_WORKERS_ENABLED", True
        )
        gas_reconciliation = await secure_config.get_service_runtime_setting(
            service, "GAS_RECONCILIATION_WORKER_ENABLED", False
        )
        group = str(await secure_config.get_service_runtime_setting(
            service, "NOYRA_WORKER_GROUP", "not set"
        ) or "not set")
        lines.append(
            f"<b>{labels[service]}</b> · Group <code>{html.escape(group)}</code>\n"
            f"Background workers: {'● ON' if _worker_control_bool(workers_enabled) else '○ OFF'} · "
            f"Gas reconciliation: {'● ON' if _worker_control_bool(gas_reconciliation) else '○ OFF'}"
        )
        rows.append([
            InlineKeyboardButton(
                style="success",
                text=f"{service.upper()} Workers {'ON' if _worker_control_bool(workers_enabled) else 'OFF'}",
                callback_data=f"reply_admin:worker_toggle:{service}:we",
            ),
            InlineKeyboardButton(
                style="success",
                text=f"Gas Recon {'ON' if _worker_control_bool(gas_reconciliation) else 'OFF'}",
                callback_data=f"reply_admin:worker_toggle:{service}:gr",
            ),
        ])
    rows.append([InlineKeyboardButton(
        style="success", text="← System / Bot Status", callback_data="reply_admin:status"
    )])
    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "reply_admin:worker_controls")
async def reply_admin_worker_controls(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage workers only in your private Noyra chat.", show_alert=True)
        return
    await _show_worker_controls(call)
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:worker_toggle:"))
async def reply_admin_worker_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage workers only in your private Noyra chat.", show_alert=True)
        return
    parts = str(call.data or "").split(":")
    if len(parts) != 4:
        await call.answer("Invalid worker control.", show_alert=True)
        return
    service, control = parts[2], parts[3]
    setting_key = {"gw": "GAS_WORKER_ENABLED", "we": "NOYRA_WORKERS_ENABLED", "gr": "GAS_RECONCILIATION_WORKER_ENABLED"}.get(control, "")
    allowed = {
        "noyraai": {"GAS_WORKER_ENABLED"},
        "noyraai2": {"NOYRA_WORKERS_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"},
        "noyraai3": {"NOYRA_WORKERS_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"},
        "noyraai4": {"NOYRA_WORKERS_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"},
        "noyraai5": {"NOYRA_WORKERS_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"},
    }
    if setting_key not in allowed.get(service, set()):
        await call.answer("Unknown worker control.", show_alert=True)
        return
    try:
        current = _worker_control_bool(await secure_config.get_service_runtime_setting(
            service, setting_key, setting_key == "NOYRA_WORKERS_ENABLED"
        ))
        await secure_config.set_service_runtime_setting(service, setting_key, not current)
        if service == "noyraai" and setting_key == "GAS_WORKER_ENABLED":
            get_settings().__dict__["GAS_WORKER_ENABLED"] = not current
    except Exception:
        logger.exception("Could not update Neon worker control for %s/%s", service, setting_key)
        await call.answer("Could not save this worker setting in Neon.", show_alert=True)
        return
    await _show_worker_controls(call)
    if service == "noyraai":
        await call.answer("Saved in Neon. Main bot switch updated.")
    else:
        await call.answer("Saved in Neon. Restart this replica to apply.")


@router.callback_query(F.data == "reply_admin:neon_migration_toggle")
async def reply_admin_neon_migration_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage Neon configuration only in your private Noyra chat.", show_alert=True)
        return
    current = bool(get_settings().NEON_CONFIG_MIGRATION_ENABLED)
    if current:
        rows = await pool().fetch(
            """
            SELECT split_part(setting_key, ':', 2) AS service_name,
                   split_part(setting_key, ':', 3) AS setting_name
            FROM noyra_runtime_config
            WHERE setting_key LIKE 'SERVICE:%'
            """
        )
        imported_settings: dict[str, set[str]] = {}
        for row in rows:
            imported_settings.setdefault(str(row["service_name"]), set()).add(
                str(row["setting_name"])
            )
        required_settings = {
            "noyraai": {"GAS_WORKER_ENABLED", "PAYSTACK_CUSTOMER_EMAIL"},
            "noyraai2": {"GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED", "NOYRA_WORKER_GROUP"},
            "noyraai3": {"GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED", "NOYRA_WORKER_GROUP"},
            "noyraai4": {"GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED", "NOYRA_WORKER_GROUP"},
            "noyraai5": {"GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED", "NOYRA_WORKER_GROUP"},
        }
        waiting = [
            service_name
            for service_name, required in required_settings.items()
            if not required.issubset(imported_settings.get(service_name, set()))
        ]
        try:
            neon_bot_token = str(await secure_config.get_encrypted_setting("BOT_TOKEN", "") or "").strip()
        except Exception:
            neon_bot_token = ""
        if not neon_bot_token or neon_bot_token == "0":
            waiting.append("Neon BOT_TOKEN")
        if waiting:
            await call.answer(
                "Keep Neon Import ON. Still waiting for: " + ", ".join(waiting),
                show_alert=True,
            )
            return
    try:
        await secure_config.set_encrypted_setting("NEON_CONFIG_MIGRATION_ENABLED", not current)
    except Exception:
        logger.exception("Could not update Neon configuration migration switch.")
        await call.answer("Could not update the Neon import switch.", show_alert=True)
        return
    await reply_admin_status(call)


@router.callback_query(F.data == "reply_admin:status")
async def reply_admin_status(

    call: CallbackQuery,

):

    role = await role_for(

        call.from_user.id

    )



    if role not in {

        "admin",

        "super_admin",

    }:

        await call.answer(

            "Admin access is required.",

            show_alert=True,

        )

        return



    counts = await repository.bot_status_counts()
    payment_mode = await repository.get_payment_mode()
    generation_paused = (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true"
    maintenance_mode = await repository.is_maintenance_mode()
    raid_reader_accounts = await repository.list_raid_reader_accounts()
    raid_reader_credentials = reader_credentials_ready()
    replica_config_rows = await pool().fetch(
        """
        SELECT split_part(setting_key, ':', 2) AS service_name, COUNT(*) AS setting_count
        FROM noyra_runtime_config
        WHERE setting_key LIKE 'SERVICE:%'
        GROUP BY split_part(setting_key, ':', 2)
        ORDER BY split_part(setting_key, ':', 2)
        """
    )
    replica_config_text = ", ".join(
        f"{str(row['service_name'])} ({int(row['setting_count'])})"
        for row in replica_config_rows
    ) or "Waiting for service startup"
    oaaketh_settings = get_settings()
    oaaketh_token_saved = bool(str(oaaketh_settings.OAAKETH_BOT_TOKEN or "").strip())
    gas_testnet_enabled = bool(oaaketh_settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY)
    gas_test_credits_enabled = bool(oaaketh_settings.GAS_TEST_CREDITS_ENABLED)
    oaaketh_runtime_status = (
        f"RUNNING · @{oaaketh_runtime.username}"
        if oaaketh_runtime.running and oaaketh_runtime.username
        else "RUNNING" if oaaketh_runtime.running else "STOPPED"
    )
    text = (
        "<b>System / Bot Status</b>\n\n"
        f"<b>Maintenance Mode:</b> {'● ON' if maintenance_mode else '○ OFF'}\n"
        f"<b>Reply Generation:</b> {'○ OFF' if generation_paused else '● ON'}\n"
        f"<b>Neon Config Import:</b> {'● ON' if get_settings().NEON_CONFIG_MIGRATION_ENABLED else '○ OFF'}\n"
        f"<b>Replica Config:</b> {html.escape(replica_config_text)}\n"
        f"<b>Payment Mode:</b> {'● ON' if payment_mode else '○ OFF'}\n"
        f"<b>Raid Reader:</b> {sum(1 for item in raid_reader_accounts if item.get('enabled'))} enabled / {len(raid_reader_accounts)} connected\n"
        f"<b>Reader Encryption:</b> {'Ready' if raid_reader_credentials else 'Not configured'}\n"
        f"<b>Oaaketh System Bot:</b> {html.escape(oaaketh_runtime_status)} · Token {'saved' if oaaketh_token_saved else 'missing'}\n"
        f"<b>Owlet API:</b> {'Configured' if owlet_client.configured else 'Not configured'} (encrypted)\n"
        f"<b>Really Simple Social API:</b> {'Configured' if rss_client.configured else 'Not configured'} (encrypted)\n"
        f"<b>SocialData API:</b> {'Configured' if str(get_settings().SOCIALDATA_API_KEY or '').strip() else 'Not configured'} (encrypted)\n"
        f"<b>TwitterAPIs.com API:</b> {'Configured' if str(get_settings().TWITTERAPIS_API_KEY or '').strip() else 'Not configured'} (encrypted)\n"
        f"<b>CoinGecko API:</b> {'Configured' if str(get_settings().COINGECKO_API_KEY or '').strip() else 'Not configured'} (encrypted)\n"
        f"<b>EVM Gas Hot Wallet:</b> {'Configured' if str(get_settings().GAS_WALLET_PRIVATE_KEY or '').strip() else 'Not configured'} (encrypted)\n"
        f"<b>Gas Network:</b> {'TESTNET' if gas_testnet_enabled else 'MAINNET'} (encrypted)\n"
        f"<b>Test USD Gas Credits:</b> {'● ON' if gas_test_credits_enabled else '○ OFF'} (encrypted)\n"
        f"<b>Treasury:</b> {'Configured' if str(get_settings().TREASURY_ADDRESS or '').strip() else 'Not configured'}\n"
        "<b>User Daily Free:</b> 10 credits (00:00 UTC reset)\n"
        "<b>Admin Daily Allowance:</b> 200 credits (00:00 UTC reset)\n\n"
        f"<b>Active Users:</b> {counts['active_users']}\n"
        f"<b>Admins:</b> {counts['reply_admins']}\n\n"
        "<i>Import ON saves missing Railway values into Neon. OFF stops new imports; saved Neon values remain active.</i>"
    )
    rows = []
    if role == "super_admin":
        rows.append([
            InlineKeyboardButton(
                style="success",
                text="Worker Controls",
                callback_data="reply_admin:worker_controls",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                style="success",
                text=f"Neon Import {'ON' if get_settings().NEON_CONFIG_MIGRATION_ENABLED else 'OFF'}",
                callback_data="reply_admin:neon_migration_toggle",
            )
        ])
        rows.append([
            InlineKeyboardButton(style="success",  text="DeepSeek API", callback_data="reply_admin:api_key:deepseek"),
            InlineKeyboardButton(style="success",  text="SocialData API", callback_data="xprovider:socialdata:open"),
        ])
        rows.append([
            InlineKeyboardButton(style="success",  text="TwitterAPIs.com API", callback_data="xprovider:twitterapis:open"),
            InlineKeyboardButton(style="success",  text="CoinGecko API", callback_data="reply_admin:api_key:coingecko"),
        ])
    if role == "super_admin":
        maintenance_button = InlineKeyboardButton(style="success", 
            text="TOMM",
            callback_data="reply_admin:maintenance_toggle",
        )
        reader_button = InlineKeyboardButton(style="success",  text="RM", callback_data="reply_admin:reader_manage"
        )
        smm_button = InlineKeyboardButton(style="success",  text="SMM Control", callback_data="smm:open"
        )
        smm_config_button = InlineKeyboardButton(style="success",  text="SMM API Settings", callback_data="smm:config"
        )
        oaaketh_token_button = InlineKeyboardButton(style="success",  text="Oaaketh Bot Token", callback_data="reply_admin:oaaketh_token"
        )
        if generation_paused:
            rows.extend([
                [
                    maintenance_button,
                    InlineKeyboardButton(style="success", 
                        text="Resume Reply Generation",
                        callback_data="reply_admin:resume_generation",
                    ),
                ],
                [reader_button],
                [oaaketh_token_button],
                [smm_button, smm_config_button],
                [
                    InlineKeyboardButton(style="success",  text="PM ON/OFF", callback_data="reply_admin:payment_mode"),
                    InlineKeyboardButton(style="success",  text="PM / SP", callback_data="reply_admin:payments"),
                ],
                [InlineKeyboardButton(style="success",  text="AUA", callback_data="reply_admin:user_usage:0")],
                [
                    InlineKeyboardButton(style="success",  text="Analytics", callback_data="reply_admin:analytics"),
                    InlineKeyboardButton(style="success",  text="AI Usage & Costs", callback_data="reply_admin:ai_usage"),
                ],
                [InlineKeyboardButton(style="success",  text="Manage Admins", callback_data="reply_admin:manage_admins")],
            ])
        else:
            rows.extend([
                [maintenance_button, reader_button],
                [oaaketh_token_button],
                [smm_button, smm_config_button],
                [InlineKeyboardButton(style="success",  text="PM ON/OFF", callback_data="reply_admin:payment_mode")],
                [
                    InlineKeyboardButton(style="success",  text="PM / SP", callback_data="reply_admin:payments"),
                    InlineKeyboardButton(style="success",  text="AUA", callback_data="reply_admin:user_usage:0"),
                ],
                [InlineKeyboardButton(style="success",  text="Analytics", callback_data="reply_admin:analytics")],
                [
                    InlineKeyboardButton(style="success",  text="AI Usage & Costs", callback_data="reply_admin:ai_usage"),
                    InlineKeyboardButton(style="success",  text="Manage Admins", callback_data="reply_admin:manage_admins"),
                ],
            ])
    if role == "super_admin":
        rows.append([InlineKeyboardButton(style="success",  text="Set Receipt Logo", callback_data="reply_admin:receipt_logo")])
        rows.append([
            InlineKeyboardButton(style="success", 
                text=f"Gas Testnet {'ON' if gas_testnet_enabled else 'OFF'}",
                callback_data="reply_admin:gas_testnet_toggle",
            ),
            InlineKeyboardButton(style="success", 
                text=f"Test Credits {'ON' if gas_test_credits_enabled else 'OFF'}",
                callback_data="reply_admin:gas_test_credits_toggle",
            ),
        ])
        rows.append([InlineKeyboardButton(style="success",  text="Gas Wallet Settings", callback_data="reply_admin:gas_wallets")])
        rows.append([InlineKeyboardButton(style="success",  text="Paystack Naira Settings", callback_data="reply_admin:paystack")])
        rows.append([InlineKeyboardButton(style="success",  text="USD Exchange Rates", callback_data="reply_admin:rates")])
        rows.append([InlineKeyboardButton(style="success", text="X Boost Rates", callback_data="reply_admin:x_boost_rates")])
    rows.append([InlineKeyboardButton(style="success",  text="← Back", callback_data="user_dashboard:open")])
    await call.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )



    await call.answer()





@router.callback_query(F.data == "reply_admin:x_boost_rates")
async def reply_admin_x_boost_rates(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage X Boost rates only in your private Noyra chat.", show_alert=True)
        return
    rates = await secure_config.get_x_boost_rates()
    labels = {
        "likes_regular": "Likes · Regular (per like)",
        "likes_special": "Likes · Whitelist (per like)",
        "reposts_regular": "Repost · Regular (per repost)",
        "reposts_special": "Repost · Whitelist (per repost)",
        "bookmarks_regular": "Bookmarks · Regular (per bookmark)",
        "bookmarks_special": "Bookmarks · Whitelist (per bookmark)",
        "views_slow_regular": "Slow Drip · Regular (per 1,000)",
        "views_slow_special": "Slow Drip · Whitelist (per 1,000)",
        "views_quick_regular": "Quick Drip · Regular (per 1,000)",
        "views_quick_special": "Quick Drip · Whitelist (per 1,000)",
        "comments_random": "Random Comments (per comment)",
        "comments_custom": "Custom Comments (per comment)",
    }
    rows = []
    for key, label in labels.items():
        rows.append([InlineKeyboardButton(
            style="success", text=f"{label}: {rates[key]} cr",
            callback_data=f"reply_admin:x_boost_rate_edit:{key}",
        )])
    rows.append([InlineKeyboardButton(style="success", text="← System / Bot Status", callback_data="reply_admin:status")])
    await call.message.edit_text(
        "<b>X Boost Rates</b>\n\n"
        "All values are encrypted in Neon. Changes apply to new orders across replicas without a restart. "
        "Existing orders keep their original charged credits.\n\n"
        "Regular and whitelist prices are managed separately. X Premium is not a credit-based service.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:x_boost_rate_edit:"))
async def reply_admin_x_boost_rate_edit(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Update X Boost rates only in your private Noyra chat.", show_alert=True)
        return
    key = str(call.data).rsplit(":", 1)[-1]
    try:
        current = await secure_config.get_x_boost_rate(key)
    except ValueError:
        await call.answer("Unknown X Boost rate.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = f"x_boost_rate_{key}"
    await call.message.edit_text(
        "<b>Update X Boost Rate</b>\n\n"
        f"Current rate: <code>{html.escape(current)}</code> credits\n\n"
        "Send the new rate as a number. Like rates may use up to 2 decimal places; "
        "all other rates must be whole numbers. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:x_boost_rates"),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:rates")
async def reply_admin_usd_rates(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage exchange rates only in your private Noyra chat.", show_alert=True)
        return
    gas_rate = Decimal(str(await secure_config.get_encrypted_setting("GAS_NGN_PER_USD", "1600")))
    credits_rate = Decimal(str(await secure_config.get_encrypted_setting("PAYSTACK_NGN_PER_USD", "1500")))
    body = (
        "<b>USD / NGN Exchange Rates</b>\n\n"
        f"<b>Gas USD Rate:</b> <code>₦{gas_rate:,.4f}</code> per $1\n"
        f"<b>Credits USD Rate:</b> <code>₦{credits_rate:,.4f}</code> per $1\n\n"
        "These rates are stored encrypted in Neon. Updating one does not change the other.\n"
        "New checkouts use the updated rate immediately; existing pending checkouts keep their saved rate."
    )
    await call.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(style="success", text="Update Gas Rate", callback_data="reply_admin:rate_edit:gas")],
        [InlineKeyboardButton(style="success", text="Update Credits Rate", callback_data="reply_admin:rate_edit:credits")],
        [InlineKeyboardButton(style="success", text="← System / Bot Status", callback_data="reply_admin:status")],
    ]))
    await call.answer()


@router.callback_query(F.data.startswith("reply_admin:rate_edit:"))
async def reply_admin_usd_rate_edit(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Update exchange rates only in your private Noyra chat.", show_alert=True)
        return
    rate_kind = str(call.data).rsplit(":", 1)[-1]
    if rate_kind not in {"gas", "credits"}:
        await call.answer("Unknown exchange rate.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = f"usd_rate_{rate_kind}"
    label = "Gas USD rate" if rate_kind == "gas" else "Credits USD rate"
    setting_key = "GAS_NGN_PER_USD" if rate_kind == "gas" else "PAYSTACK_NGN_PER_USD"
    fallback = "1600" if rate_kind == "gas" else "1500"
    current = await secure_config.get_encrypted_setting(setting_key, fallback)
    await call.message.edit_text(
        f"<b>Update {label}</b>\n\n"
        f"Current rate: <code>₦{html.escape(str(current or fallback))}</code> per $1\n\n"
        "Send the new Naira amount for $1 (example: <code>1600</code>).\n"
        "You can use up to 4 decimal places. Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:rates"),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:receipt_logo")
async def reply_admin_receipt_logo(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Set the receipt logo only in your private Noyra chat.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "gas_receipt_logo"
    await call.message.answer(
        "<b>Set Noyra Receipt Logo</b>\n\n"
        "Send a square PNG, JPG or WEBP image under 2 MB. It will appear beside Noyra AI on all Gas receipts, including older receipt links.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )
    await call.answer()


@router.callback_query(F.data == "reply_admin:gas_testnet_toggle")
async def reply_admin_gas_testnet_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage Gas testnet mode only in your private Noyra chat.", show_alert=True)
        return

    currently_enabled = bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
    enable = not currently_enabled
    try:
        await secure_config.set_encrypted_setting("GAS_NATIVE_PURCHASES_TESTNET_ONLY", enable)
    except Exception:
        logger.exception("[GAS TESTNET CONFIG] Could not persist network mode.")
        await call.answer("Could not save Gas network mode. No setting was changed.", show_alert=True)
        return

    await call.answer("Gas Testnet mode enabled." if enable else "Gas Mainnet mode enabled.", show_alert=True)
    await call.message.edit_text(
        "<b>Gas Network Mode Updated</b>\n\n"
        f"Network: <b>{'TESTNET' if enable else 'MAINNET'}</b>\n"
        "Native Purchase availability: unchanged\n"
        "Test USD Gas credit grants: unchanged\n\n"
        "Only the network-mode setting was changed. Native Purchase and Test Credits remain independent.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )


@router.callback_query(F.data == "reply_admin:gas_test_credits_toggle")
async def reply_admin_gas_test_credits_toggle(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != ChatType.PRIVATE:
        await call.answer("Manage Test USD Gas credits only in your private Noyra chat.", show_alert=True)
        return

    currently_enabled = bool(get_settings().GAS_TEST_CREDITS_ENABLED)
    enable = not currently_enabled
    try:
        await secure_config.set_encrypted_setting("GAS_TEST_CREDITS_ENABLED", enable)
    except Exception:
        logger.exception("[GAS TEST CREDITS CONFIG] Could not persist test-credit setting.")
        await call.answer("Could not save Test Credits setting. No setting was changed.", show_alert=True)
        return

    await call.answer("Test USD Gas credits enabled." if enable else "Test USD Gas credits disabled.", show_alert=True)
    await call.message.edit_text(
        "<b>Test USD Gas Credits Updated</b>\n\n"
        f"Test credit grants: <b>{'ON' if enable else 'OFF'}</b>\n"
        "Gas network mode: unchanged\n"
        "Native Purchase availability: unchanged\n\n"
        "Only the test-credit grant setting was changed.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )


@router.callback_query(F.data == "reply_admin:oaaketh_token")
async def reply_admin_oaaketh_token(call: CallbackQuery):
    if await role_for(call.from_user.id) != "super_admin":
        await call.answer("Super Admin access is required.", show_alert=True)
        return
    if call.message.chat.type != "private":
        await call.answer("Open the Super Admin panel in your private Noyra chat.", show_alert=True)
        return
    _pending_admin_actions[int(call.from_user.id)] = "oaaketh_bot_token"
    await call.message.edit_text(
        "<b>Replace Oaaketh System Bot Token</b>\n\n"
        "Send the new Telegram bot token here. Noyra will validate it with Telegram "
        "before saving it encrypted in Neon and switching Oaaketh over.\n\n"
        "The existing token and running bot remain unchanged if validation or secure saving fails.\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=_back_to_admin_keyboard("reply_admin:status"),
    )
    await call.answer()


async def _handle_pending_admin_action(

    message: Message,

) -> bool:

    action = _pending_admin_actions.get(

        message.from_user.id

    )



    if not action:

        return False



    role = await role_for(

        message.from_user.id

    )



    if action == "user_search":
        if role not in {"admin", "super_admin"}:
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
    elif action == "user_suspend_search":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
    elif role != "super_admin":
        _pending_admin_actions.pop(message.from_user.id, None)
        return False



    raw = (

        message.text

        or ""

    ).strip()

    if action.startswith("x_boost_rate_"):
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Update X Boost rates only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("X Boost rate update cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:x_boost_rates"))
            return True
        key = action.removeprefix("x_boost_rate_")
        try:
            normalized_rate = await secure_config.set_x_boost_rate(key, raw)
        except ValueError as exc:
            await message.answer(f"{html.escape(str(exc))} Send a valid rate or /cancel.", parse_mode=ParseMode.HTML)
            return True
        except Exception:
            logger.exception("[X BOOST RATE] Could not save encrypted rate; previous value remains active.")
            await message.answer("Could not securely save the X Boost rate. The previous rate remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(
            "<b>X Boost rate updated.</b>\n\n"
            f"Rate: <code>{html.escape(normalized_rate)}</code> credits\n"
            "Encrypted in Neon. New orders across all replicas use this rate immediately; existing orders are unchanged.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="X Boost Rates", callback_data="reply_admin:x_boost_rates"),
                InlineKeyboardButton(style="success", text="System / Bot Status", callback_data="reply_admin:status"),
            ]]),
        )
        return True

    if action in {"usd_rate_gas", "usd_rate_credits"}:
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Update exchange rates only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Exchange-rate update cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:rates"))
            return True
        try:
            parsed_rate = Decimal(raw.replace(",", "").strip())
            if not parsed_rate.is_finite() or parsed_rate <= 0 or parsed_rate > Decimal("10000000"):
                raise InvalidOperation
            if max(0, -parsed_rate.as_tuple().exponent) > 4:
                raise InvalidOperation
            normalized_rate = format(parsed_rate.quantize(Decimal("0.0001")).normalize(), "f")
            setting_key = "GAS_NGN_PER_USD" if action == "usd_rate_gas" else "PAYSTACK_NGN_PER_USD"
            await secure_config.set_encrypted_setting(setting_key, normalized_rate)
        except (InvalidOperation, ValueError, TypeError):
            await message.answer("Enter a valid positive Naira rate, up to 4 decimal places (maximum ₦10,000,000), or /cancel.")
            return True
        except Exception:
            logger.exception("[USD RATE] Could not save encrypted exchange rate; rate was not changed.")
            await message.answer("Could not securely save the exchange rate. The previous rate remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        label = "Gas" if action == "usd_rate_gas" else "Credits"
        await message.answer(
            f"<b>{label} USD rate updated.</b>\n\n"
            f"New rate: <code>₦{Decimal(normalized_rate):,.4f}</code> per $1\n"
            "Saved encrypted in Neon. New checkouts use it immediately; existing pending checkouts are unchanged.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success", text="USD Exchange Rates", callback_data="reply_admin:rates"),
                InlineKeyboardButton(style="success", text="System / Bot Status", callback_data="reply_admin:status"),
            ]]),
        )
        return True

    if action == "gas_receipt_logo":
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Receipt logo setup cancelled.")
            return True
        image_file = message.photo[-1] if message.photo else message.document
        if not image_file or (message.document and not str(message.document.mime_type or "").startswith("image/")):
            await message.answer("Send a PNG, JPG or WEBP image, or /cancel.")
            return True
        if int(getattr(image_file, "file_size", 0) or 0) > 2_000_000:
            await message.answer("That image is too large. Send an image under 2 MB.")
            return True
        try:
            remote_file = await message.bot.get_file(image_file.file_id)
            buffer = io.BytesIO()
            await message.bot.download_file(remote_file.file_path, destination=buffer)
            image_bytes = buffer.getvalue()
            if not image_bytes or len(image_bytes) > 2_000_000:
                raise ValueError("Invalid image size.")
            if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif image_bytes.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
                mime = "image/webp"
            else:
                raise ValueError("Unsupported image format.")
            data_url = f"data:{mime};base64," + base64.b64encode(image_bytes).decode("ascii")
            await repository.set_bot_setting("gas_receipt_logo_data_url", data_url)
        except Exception:
            logger.exception("[GAS RECEIPT] Could not save receipt logo.")
            await message.answer("I couldn't save that logo. Try a PNG, JPG or WEBP under 2 MB.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer("Noyra receipt logo updated. New and existing receipt links will use it.")
        return True

    if action in {"credit_whitelist_add", "credit_whitelist_remove"}:
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Credits Purchase Whitelist action cancelled.")
            return True
        if not raw:
            await message.answer("Send a username, Noyra ID or Telegram ID, or /cancel.")
            return True
        user = await repository.find_user_account(raw)
        if not user:
            await message.answer("No Noyra account matched that identifier. Try again or send /cancel.")
            return True
        user_id = int(user["telegram_id"])
        if str(user["role"] or "user") == "super_admin":
            await message.answer("Super Admin accounts cannot be added to the purchase whitelist.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        if action == "credit_whitelist_add":
            added = await pool().fetchrow(
                """INSERT INTO credit_purchase_whitelist(telegram_id,added_by)
                   VALUES($1,$2) ON CONFLICT(telegram_id) DO NOTHING
                   RETURNING telegram_id""",
                user_id, int(message.from_user.id),
            )
            if not added:
                await message.answer("That user is already on the Credits Purchase Whitelist.")
                return True
            notice = (
                "<b>Credit Rate Activated</b>\n\n"
                "Your special rate is now active:\n\n"
                "₦1,000 / 1,000 credits\n"
                "$0.75 / 1,000 credits"
            )
        else:
            removed = await pool().fetchrow(
                "DELETE FROM credit_purchase_whitelist WHERE telegram_id=$1 RETURNING telegram_id",
                user_id,
            )
            if not removed:
                await message.answer("That user is not currently on the Credits Purchase Whitelist.")
                return True
            notice = (
                "<b>Credit Rate Updated</b>\n\n"
                "Your special rate is now deactivated. Future purchases use the standard rate."
            )
        try:
            await message.bot.send_message(
                user_id, notice, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success",  text="My Credits", callback_data="credits:open"),
                ]]),
            )
        except Exception:
            logger.warning("Could not send credit whitelist notification to user %s", user_id, exc_info=True)
            await message.answer("Whitelist updated, but Telegram could not deliver the user notification.")
            return True
        await message.answer(
            "User added to the Credits Purchase Whitelist." if action == "credit_whitelist_add"
            else "User removed from the Credits Purchase Whitelist.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Open Whitelist", callback_data="credit_whitelist:open")
            ]]),
        )
        return True

    if action == "credit_buyer_search":
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Buyer search cancelled.")
            return True
        if not raw:
            await message.answer("Send a username, Noyra ID or Telegram ID, or /cancel.")
            return True
        user = await repository.find_user_account(raw)
        if not user:
            await message.answer("No Noyra account matched that identifier. Try again or send /cancel.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        body, markup = await _revenue_buyer_record_content(int(user["telegram_id"]), dict(user), 0)
        await message.answer(body, parse_mode=ParseMode.HTML, reply_markup=markup)
        return True

    if action in {"x_views_bonus_credits", "x_views_bonus_days"}:
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("X Views bonus setting cancelled.", reply_markup=_back_to_admin_keyboard("xviews_admin:settings"))
            return True
        if not raw.isdigit():
            await message.answer("Send a whole number or /cancel.")
            return True
        value = int(raw)
        if action == "x_views_bonus_credits":
            if value < 1 or value > 10000:
                await message.answer("Bonus credits must be between 1 and 10,000.")
                return True
            await repository.set_x_views_bonus_setting("x_views_bonus_credits", str(value))
            label = f"{value:,} credits per user"
        else:
            if value < 1 or value > 90:
                await message.answer("Expiry must be between 1 and 90 days.")
                return True
            await repository.set_x_views_bonus_setting("x_views_bonus_days", str(value))
            label = f"{value} days"
        _pending_admin_actions.pop(message.from_user.id, None)
        await message.answer(
            f"X Views bonus setting updated: <b>{html.escape(label)}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("xviews_admin:settings"),
        )
        return True

    if action == "oaaketh_bot_token":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != "private":
            await message.answer("Send the Oaaketh bot token only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer(
                "Oaaketh bot token replacement cancelled.",
                reply_markup=_back_to_admin_keyboard("reply_admin:status"),
            )
            return True
        if len(raw) < 30 or len(raw) > 256:
            try:
                await message.delete()
            except Exception:
                pass
            await message.answer("That token length looks invalid. Send the Telegram bot token again or /cancel.")
            return True
        try:
            await oaaketh_runtime.replace_token(raw)
        except ValueError:
            try:
                await message.delete()
            except Exception:
                pass
            await message.answer(
                "That doesn't look like a valid Telegram bot token. The saved token and running bot were not changed. Try again or /cancel."
            )
            return True
        except Exception:
            logger.exception("[OAAKETH CONFIG] Replacement token failed; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await message.answer(
                "Telegram could not validate or securely save that token. The existing running bot was left unchanged. Send another token or /cancel."
            )
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        running = oaaketh_runtime.running
        await message.answer(
            "<b>Oaaketh bot token saved securely.</b>\n\n"
            "The replacement was validated by Telegram and encrypted in Neon runtime config.\n"
            f"Runtime: <b>{'RUNNING' if running else 'STOPPED · bot remains disabled'}</b>\n"
            "No Railway variable or database reset is required.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:status"),
        )
        return True

    if action == "gas_ton_wallet_mnemonic":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message,"Send the TON recovery phrase only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message,"TON Gas wallet setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        try:
            address = native_gas_adapter.ton.validate_private_key(raw)
        except GasNetworkError as exc:
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,f"{html.escape(str(exc))} Send the 24-word phrase again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("GAS_TON_WALLET_MNEMONIC", " ".join(raw.split()))
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted TON wallet phrase; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,"Could not securely save the TON wallet phrase. The previous wallet remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await _gas_answer(message,
            "<b>TON Gas hot wallet saved securely.</b>\n\n"
            f"Wallet V5R1 Mainnet address: <code>{html.escape(address)}</code>\n"
            "The recovery phrase is encrypted in Neon runtime config and will not be shown again.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action == "gas_toncenter_api_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message,"Send the TON Center API key only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message,"TON Center API key setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        if len(raw) < 8 or len(raw) > 500:
            await _gas_answer(message,"That API key length looks invalid. Send it again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("TONCENTER_API_KEY", raw)
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted TON Center API key; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,"Could not securely save the TON Center API key. The previous key remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await _gas_answer(message,
            "<b>TON Center API key saved encrypted.</b>\n\nTON native purchases will use TON Center API v2, not Alchemy.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action.startswith("gas_non_evm_wallet:"):
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message, "Send this wallet key only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message, "Non-EVM Gas wallet setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        parts = action.split(":")
        if len(parts) != 3 or parts[1] not in {"tron", "sui", "aptos", "near"} or parts[2] not in {"mainnet", "testnet"}:
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        network, environment = parts[1], parts[2]
        key_id = f"{network}:{environment}"
        try:
            wallet_map = json.loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
            if not isinstance(wallet_map, dict):
                raise ValueError("invalid wallet map")
            if network == "near":
                near_parts = raw.strip().split(maxsplit=1)
                if len(near_parts) != 2:
                    raise ValueError("NEAR requires account ID and private key.")
                account_id = validate_near_destination(near_parts[0])
                private_key = near_parts[1].strip()
                address = validate_non_evm_wallet(network, private_key)
                wallet_map[key_id] = {"account_id": account_id, "private_key": private_key}
            else:
                address = validate_non_evm_wallet(network, raw)
                wallet_map[key_id] = raw.strip().lower().removeprefix("0x")
        except (GasWalletValidationError, TypeError, ValueError):
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message, "That private key is invalid. For NEAR, use the exported ed25519:Base58 key or a 64-character hex seed; for other networks use a 64-character hex seed. Send /cancel to stop.")
            return True
        try:
            await secure_config.set_encrypted_setting("GAS_NON_EVM_WALLETS_JSON", json.dumps(wallet_map, separators=(",", ":")))
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted non-EVM wallet key; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message, "Could not securely save this wallet key. The previous key remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await _gas_answer(
            message,
            f"<b>{network.upper()} {environment.upper()} wallet saved encrypted.</b>\n\n"
            f"{'Signer account ID' if network == 'near' else 'Public address'}: <code>{html.escape(account_id if network == 'near' else address)}</code>\n"
            "The private key is never displayed or logged. Mainnet broadcasts remain locked until explicitly approved.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action.startswith("gas_multichain_wallet:"):
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message, "Send this hot-wallet key only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message, "Multichain Gas wallet setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        key_id = action.split(":", 1)[1]
        if key_id not in {f"{network}:{environment}" for network in ("opbnb", "cronos", "berachain", "monad", "hyperevm", "sei", "zksync") for environment in ("mainnet", "testnet")}:
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        try:
            address = payment_service.validate_gas_wallet_private_key(raw)
            wallet_map = json.loads(str(get_settings().GAS_MULTICHAIN_WALLETS_JSON or "{}"))
            if not isinstance(wallet_map, dict):
                raise ValueError("invalid wallet map")
            wallet_map[key_id] = raw
        except (PaymentError, TypeError, ValueError):
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message, "That EVM key is invalid or wallet settings could not be read. Send it again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("GAS_MULTICHAIN_WALLETS_JSON", json.dumps(wallet_map, separators=(",", ":")))
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted multichain wallet key; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message, "Could not securely save this wallet key. The previous key remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        network_name, environment = key_id.split(":", 1)
        await _gas_answer(
            message,
            f"<b>{html.escape(network_name.upper())} {environment.upper()} wallet saved encrypted.</b>\n\n"
            f"Public address: <code>{html.escape(address)}</code>\n"
            "The private key is never displayed or logged.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action.startswith("gasr_cfg:") or action.startswith("gasr_val:"):
        _pending_admin_actions.pop(message.from_user.id, None)
        if role != "super_admin" or not gas_readiness.is_super_admin(message.from_user.id):
            return False
        if raw.lower() == "/cancel":
            await _gas_answer(message, "Cancelled.", reply_markup=_back_to_admin_keyboard("gasr:list"))
            return True
        kind, key, env = action.split(":")
        try:
            if kind == "gasr_cfg":
                reserve, transfer, address = raw.split()
                await gas_readiness.set_config(key, env, message.from_user.id, min_reserve=reserve,
                                               representative_transfer=transfer, expected_address=address)
                done = "Saved. The pair is LOCKED until you unlock it."
            else:
                await gas_readiness.record_testnet_validation(key, message.from_user.id, raw)
                done = "Testnet validation recorded."
        except (gas_readiness.ReadinessError, ValueError) as exc:
            await _gas_answer(message, f"Not saved: {html.escape(str(exc))[:300]}", reply_markup=_back_to_admin_keyboard("gasr:list"))
            return True
        await _gas_answer(message, done, reply_markup=_back_to_admin_keyboard("gasr:list"))
        return True

    if action == "gas_solana_wallet_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message,"Send the Solana hot-wallet key only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message,"Solana Gas wallet key update cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        try:
            address = native_gas_adapter.solana.validate_private_key(raw)
        except GasNetworkError as exc:
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,f"{html.escape(str(exc))} Send the key again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("GAS_SOLANA_WALLET_PRIVATE_KEY", raw)
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted Solana hot-wallet key; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,"Could not securely save the Solana hot-wallet key. The previous key remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await _gas_answer(message,
            "<b>Solana Gas hot-wallet key saved securely.</b>\n\n"
            f"Public address: <code>{html.escape(address)}</code>\n"
            "The private key is encrypted in Neon runtime config and will not be shown again.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action == "gas_evm_wallet_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await _gas_answer(message,"Send the EVM hot-wallet key only in your private Noyra chat.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await _gas_answer(message,"Gas wallet key update cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"))
            return True
        try:
            address = payment_service.validate_gas_wallet_private_key(raw)
        except PaymentError as exc:
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,f"{html.escape(str(exc))} Send the key again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("GAS_WALLET_PRIVATE_KEY", raw)
        except Exception:
            logger.exception("[GAS WALLET] Could not save encrypted EVM hot-wallet key; secret was not logged.")
            try:
                await message.delete()
            except Exception:
                pass
            await _gas_answer(message,"Could not securely save the EVM hot-wallet key. The previous key remains active.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await _gas_answer(message,
            "<b>EVM Gas hot-wallet key saved securely.</b>\n\n"
            f"Public address: <code>{html.escape(address)}</code>\n"
            "The private key is encrypted in Neon runtime config and will not be shown again.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:gas_wallets"),
        )
        return True

    if action in {"deepseek_api_key", "socialdata_api_key", "twitterapis_api_key", "coingecko_api_key"}:
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != "private":
            await message.answer("Please send API keys only in your private chat with Noyra.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("API key setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:status"))
            return True
        if len(raw) < 8 or len(raw) > 500 or raw == "0":
            await message.answer("That API key length looks invalid. Send it again or /cancel.")
            return True
        setting_key, label = {
            "deepseek_api_key": ("DEEPSEEK_API_KEY", "DeepSeek"),
            "socialdata_api_key": ("SOCIALDATA_API_KEY", "SocialData"),
            "twitterapis_api_key": ("TWITTERAPIS_API_KEY", "TwitterAPIs.com"),
            "coingecko_api_key": ("COINGECKO_API_KEY", "CoinGecko"),
        }[action]
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        try:
            await secure_config.set_encrypted_setting(setting_key, raw)
        except Exception:
            logger.exception("Could not save encrypted %s API key", label)
            await message.answer(f"Could not save {label} API key. Please try again.")
            return True
        await message.answer(
            f"<b>{label} API key saved encrypted.</b>\n\nIt is stored in Noyra AI's shared database. Oaak.eth settings are untouched.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:status"),
        )
        return True

    if action == "the_owlet_api_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Please send The Owlet API key only in your private chat with Noyra.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("The Owlet API key setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:status"))
            return True
        if len(raw) < 8 or len(raw) > 500:
            await message.answer("That API key length looks invalid. Send the key again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("THE_OWLET_API_KEY", raw)
        except Exception:
            logger.exception("[THE_OWLET CONFIG] Could not save encrypted API key; value was not logged.")
            await message.answer("I couldn't save The Owlet API key securely. Try again.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(
            "<b>The Owlet API key saved securely.</b>\n\nEncrypted in Neon runtime config. Fetch the service catalogue from SMM API Settings.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("theowlet:config"),
        )
        return True

    if action == "owlet_api_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != "private":
            await message.answer("Please send the Owlet API key only in your private chat with Noyra.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Owlet API key setup cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:status"))
            return True
        if len(raw) < 8 or len(raw) > 500:
            await message.answer("That API key length looks invalid. Send the key again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("OWLET_API_KEY", raw)
        except Exception:
            logger.exception("[OWLET CONFIG] Could not save encrypted API key; value was not logged.")
            await message.answer("I couldn't save the Owlet API key securely. Check encrypted config is enabled and try again.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(
            "<b>Owlet API key saved securely.</b>\n\n"
            "It is encrypted in Neon runtime config and active in this bot process.\n"
            "Open System / Bot Status → SMM API Settings to check configuration, then SMM Control to test balance/catalogue.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:status"),
        )
        return True

    if action == "rss_api_key":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != "private":
            await message.answer("Please send the Really Simple Social API key only in your private chat with Noyra.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer(
                "Really Simple Social API key setup cancelled.",
                reply_markup=_back_to_admin_keyboard("reply_admin:status"),
            )
            return True
        if len(raw) < 8 or len(raw) > 500:
            await message.answer("That API key length looks invalid. Send the key again or /cancel.")
            return True
        try:
            await secure_config.set_encrypted_setting("RSS_API_KEY", raw)
        except Exception:
            logger.exception("[RSS CONFIG] Could not save encrypted API key; value was not logged.")
            await message.answer(
                "I couldn't save the Really Simple Social API key securely. "
                "Check encrypted config is enabled and try again."
            )
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(
            "<b>Really Simple Social API key saved securely.</b>\n\n"
            "It is encrypted in Neon runtime config and active in this bot process.\n"
            "Open System / Bot Status → SMM API Settings → Really Simple Social API Settings "
            "to check configuration, then use SMM Control to test its balance and catalogue.",
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:status"),
        )
        return True

    if action == "paystack_setup":
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            return False
        if message.chat.type != "private":
            await message.answer("Please send Paystack credentials only in your private chat with Noyra.")
            return True
        if raw.lower() == "/cancel":
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer("Paystack setup cancelled.")
            return True
        parts = [part.strip() for part in raw.split("|")]
        if len(parts) != 2:
            await message.answer("Send exactly two values: PAYSTACK_SECRET_KEY | WEBHOOK_SIGNING_SECRET (or -).")
            return True
        secret_key, webhook_secret = parts
        if not (secret_key.startswith("sk_test_") or secret_key.startswith("sk_live_")):
            await message.answer("That does not look like a Paystack Secret Key. Use the sk_test_ or sk_live_ key, not a public key.")
            return True
        if webhook_secret == "-":
            webhook_secret = ""
        try:
            await message.delete()
        except Exception:
            pass
        try:
            await secure_config.set_encrypted_setting("PAYSTACK_SECRET_KEY", secret_key)
            await secure_config.set_encrypted_setting("PAYSTACK_WEBHOOK_SECRET", webhook_secret)
            await secure_config.set_encrypted_setting("PAYSTACK_ENABLED", False)
            await _migrate_paystack_legacy_settings()
        except Exception:
            logger.exception("[PAYSTACK CONFIG] Could not save encrypted credentials; values were not logged.")
            _pending_admin_actions.pop(message.from_user.id, None)
            await message.answer(
                "I couldn't save Paystack credentials securely. Check that encrypted Noyra settings are enabled, then configure again.",
                reply_markup=_back_to_admin_keyboard("reply_admin:paystack"),
            )
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        settings = get_settings()
        missing = []
        if not settings.PAYSTACK_CUSTOMER_EMAIL:
            missing.append("business email")
        if not settings.PAYSTACK_NGN_PER_USD:
            missing.append("NGN/USD rate")
        suffix = ("\n\nStill missing: " + ", ".join(missing) + ".") if missing else ""
        await message.answer(
            "<b>Paystack credentials saved securely.</b>\n\n"
            "Naira payments remain disabled until you test the API connection and enable Paystack. "
            "The existing NGN/USD rate is preserved. Register this webhook URL in Paystack:\n"
            f"<code>{html.escape(settings.PUBLIC_BASE_URL.strip().rstrip('/') + '/webhooks/paystack')}</code>"
            + suffix,
            parse_mode=ParseMode.HTML,
            reply_markup=_back_to_admin_keyboard("reply_admin:paystack"),
        )
        return True


    if action in {"gift_target", "purchase_target", "gift_amount", "broadcast_content", "adj_input"}:
        if role != "super_admin":
            _pending_admin_actions.pop(message.from_user.id, None)
            _pending_credit_gifts.pop(message.from_user.id, None)
            _pending_broadcasts.pop(message.from_user.id, None)
            return False
        if raw.lower() == "/cancel":
            pending_credit = _pending_credit_gifts.get(message.from_user.id)
            if action == "adj_input" and pending_credit:
                back_route = f"reply_admin:user:{pending_credit['target_id']}"
            elif action == "gift_amount" and pending_credit:
                back_route = str(pending_credit.get("return_route") or "user_dashboard:open")
            elif action in {"gift_target", "purchase_target"}:
                back_route = "reply_admin:gift"
            else:
                back_route = "user_dashboard:open"
            _pending_admin_actions.pop(message.from_user.id, None)
            _pending_credit_gifts.pop(message.from_user.id, None)
            _pending_broadcasts.pop(message.from_user.id, None)
            await message.answer("Action cancelled.", reply_markup=_back_to_admin_keyboard(back_route))
            return True
        if action == "adj_input":
            pending = _pending_credit_gifts.get(message.from_user.id)
            if not pending:
                _pending_admin_actions.pop(message.from_user.id, None)
                await message.answer(
                    "This adjustment prompt is no longer active. Open the user profile and try again."
                )
                return True
            mode = pending.get("adjust_mode")
            target_id = int(pending["target_id"])
            command = raw.strip().lower()
            try:
                if mode == "nt":
                    if command == "unlock":
                        result = await repository.adjust_nontransferable_credits(target_id, "unlock", None,
                            admin_telegram_id=message.from_user.id)
                        detail = f"Unlocked {result['amount']:,} credits for transfer."
                    elif command == "all":
                        result = await repository.adjust_nontransferable_credits(target_id, "lock", None,
                            admin_telegram_id=message.from_user.id)
                        detail = f"Locked all transferable credits ({result['amount']:,})."
                    elif raw.isdigit() and int(raw) > 0:
                        result = await repository.adjust_nontransferable_credits(target_id, "lock", int(raw),
                            admin_telegram_id=message.from_user.id)
                        detail = f"Locked {result['amount']:,} credits."
                    else:
                        await message.answer("Send a positive whole number, All, Unlock, or /cancel.")
                        return True
                elif mode in {"dd_pc", "dd_gc"}:
                    selected_pool = "pc" if mode == "dd_pc" else "gc"
                    pool_label = "P•C" if selected_pool == "pc" else "G•C"
                    if command == "all":
                        result = await repository.deduct_admin_credits(
                            target_id, None, admin_telegram_id=message.from_user.id,
                            credit_pool=selected_pool,
                        )
                    elif raw.isdigit() and int(raw) > 0:
                        result = await repository.deduct_admin_credits(
                            target_id, int(raw), admin_telegram_id=message.from_user.id,
                            credit_pool=selected_pool,
                        )
                    else:
                        await message.answer("Send a positive whole number, All, or /cancel.")
                        return True
                    detail = f"Deducted {result['amount']:,} {pool_label} credits."
                else:
                    await message.answer("Invalid adjustment. Start again from the user profile.")
                    return True
            except ValueError as exc:
                await message.answer(html.escape(str(exc)))
                return True
            except Exception:
                logger.exception("[CREDIT ADJUST] Failed admin=%s target=%s", message.from_user.id, target_id)
                await message.answer("Credit adjustment failed. No success was recorded.")
                return True
            _pending_admin_actions.pop(message.from_user.id, None)
            _pending_credit_gifts.pop(message.from_user.id, None)
            balances = await repository.get_credit_balances(target_id)
            await message.answer(
                f"<b>Credit Adjustment Complete</b>\n\n{html.escape(detail)}\n"
                f"Purchased balance: <b>{balances['purchased']:,}</b>\n"
                f"Transferable: <b>{await repository.get_giftable_balance(target_id):,}</b>\n"
                f"Total available: <b>{balances['total']:,}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=_back_to_admin_keyboard(f"reply_admin:user:{target_id}"),
            )
            return True
        if action in {"gift_target", "purchase_target"}:
            if not raw:
                await message.answer("Send a Noyra User ID, Telegram username, or Telegram ID.")
                return True
            user = await repository.find_user_account(raw)
            if not user or str(user.get("role", "user")).lower() != "user":
                await message.answer("No ordinary Noyra user matched that identifier. Try again or /cancel.")
                return True
            mode = "purchase" if action == "purchase_target" else "gift"
            _pending_credit_gifts[message.from_user.id] = {
                "target_id": int(user["telegram_id"]),
                "user": dict(user),
                "credit_mode": mode,
                "return_route": f"reply_admin:credit_mode:{mode}",
            }
            _pending_admin_actions[message.from_user.id] = "gift_amount"
            name = html.escape(str(user.get("display_name") or user.get("username") or user["telegram_id"]))
            label = "P•C · Purchased Credit" if mode == "purchase" else "G•C · Gift Credit"
            await message.answer(
                f"<b>{label}</b>\n\nRecipient: {name}\nNoyra ID: <code>{html.escape(str(user.get('user_id') or ''))}</code>\nTelegram ID: <code>{int(user['telegram_id'])}</code>\n\nNow send the credit amount.",
                parse_mode=ParseMode.HTML, reply_markup=_back_to_admin_keyboard(f"reply_admin:credit_mode:{mode}"),
            )
            return True
        if action == "gift_amount":
            if not raw.isdigit() or not 1 <= int(raw) <= 1_000_000_000:
                await message.answer("Enter a whole number from 1 to 1,000,000,000 credits, or /cancel.")
                return True
            pending = _pending_credit_gifts.get(message.from_user.id)
            if not pending:
                _pending_admin_actions.pop(message.from_user.id, None)
                await message.answer("Gift session expired. Start Send Credit again.")
                return True
            amount = int(raw)
            pending["amount"] = amount
            user = pending["user"]
            name = html.escape(str(user.get("display_name") or user.get("username") or pending["target_id"]))
            balance = await repository.get_credit_balance(int(pending["target_id"]))
            is_purchase = str(pending.get("credit_mode") or "gift") == "purchase"
            mode_label = "P•C · Purchased Credit" if is_purchase else "G•C · Gift Credit"
            await message.answer(
                f"<b>Confirm {mode_label}</b>\n\n"
                f"Recipient: {name}\nNoyra ID: <code>{html.escape(str(user.get('user_id') or ''))}</code>\n"
                f"Telegram ID: <code>{int(pending['target_id'])}</code>\n"
                f"Credits: <b>{amount:,}</b>\n"
                f"Current balance: <b>{balance:,}</b>\n"
                f"New balance: <b>{balance + amount:,}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(style="success",  text="Confirm & Send Credits", callback_data=f"reply_admin:gift_confirm:{amount}")],
                    [InlineKeyboardButton(style="success",  text="Cancel", callback_data="reply_admin:gift_cancel")],
                ]),
            )
            return True
    if action == "broadcast_content":
            if not (message.text or message.caption or message.photo or message.video or message.document):
                await message.answer("Send a text message, photo, video, or document (optionally with a caption).")
                return True
            broadcast_text = str(message.text or message.caption or "").lower().replace("𝕏", "x")
            is_x_boost_announcement = any(
                service in broadcast_text
                for service in ("x views", "x bookmarks", "x repost", "x followers", "x likes", "x comment", "x comments")
            )
            _pending_broadcasts[message.from_user.id] = {
                "chat_id": int(message.chat.id),
                "message_id": int(message.message_id),
                "x_boost_announcement": is_x_boost_announcement,
            }
            _pending_admin_actions.pop(message.from_user.id, None)
            recipients = await repository.count_broadcast_recipients()
            await message.answer(
                "<b>Review Broadcast</b>\n\n"
                f"Active user accounts: <b>{recipients:,}</b>\n\n"
                "This will copy your announcement to every active ordinary user. Nothing is sent until you confirm.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(style="success",  text="Confirm & Broadcast", callback_data="reply_admin:broadcast_confirm")],
                    [InlineKeyboardButton(style="success",  text="Cancel", callback_data="reply_admin:broadcast_cancel")],
                ]),
            )
            return True



    if action in {"user_search", "user_suspend_search"}:
        if raw.lower() in {"/cancel", "/start"}:
            _pending_admin_actions.pop(message.from_user.id, None)
            await _clear_admin_user_search_session(int(message.from_user.id))
            await _save_user_workflow_state(int(message.from_user.id))
            await message.answer("User search cancelled.", reply_markup=_back_to_admin_keyboard("reply_admin:users"))
            return True
        if not raw:
            await message.answer("Send a Noyra User ID, Telegram ID, or username.")
            return True
        viewer_role = await role_for(message.from_user.id)
        try:
            user = await repository.find_user_account(raw)
        except Exception:
            logger.exception("[USER SEARCH] Database lookup failed for identifier=%r viewer=%s", raw, viewer_role)
            await message.answer("I couldn't search the database just now. Your search is still active; send the ID or username again.")
            return True
        if not user:
            await message.answer("No matching user was found. Your search is still active; try the Noyra ID, Telegram ID, or @username again.")
            return True
        _pending_admin_actions.pop(message.from_user.id, None)
        await _clear_admin_user_search_session(int(message.from_user.id))
        await _save_user_workflow_state(int(message.from_user.id))
        await _render_user_profile(message, dict(user), viewer_role=viewer_role)
        return True

    if action == "beta_limit":
        if not raw.isdigit():
            await message.answer("Send a valid whole-number daily limit.")
            return True
        new_limit = int(raw)
        if new_limit < 1 or new_limit > 1000:
            await message.answer("Daily limit must be between 1 and 1000.")
            return True
        await repository.set_beta_daily_generation_limit(new_limit)
        _pending_admin_actions.pop(message.from_user.id, None)
        await message.answer(
            "Free Beta Daily Limit Updated\n\n"
            f"{new_limit} successful generations per user per day.",
            reply_markup=_back_to_admin_keyboard("reply_admin:status"),
        )
        return True

    if not raw.isdigit():
        await message.answer("Send a valid numeric Telegram ID."

        )

        return True



    target_id = int(

        raw

    )



    settings = get_settings()



    if action == "add":

        if target_id in settings.super_admin_ids:

            await message.answer(

                "That account is already a Super Admin.",

                reply_markup=(

                    _back_to_admin_keyboard("reply_admin:manage_admins")

                ),

            )



            _pending_admin_actions.pop(

                message.from_user.id,

                None,

            )



            return True



        await repository.add_reply_admin(

            target_id,

            added_by=message.from_user.id,

        )

        await _notify_role_change(
            message.bot, target_id=target_id, event="promoted",
            actor_id=message.from_user.id,
        )


        (

            display_name,

            username,

        ) = await _resolve_admin_identity(

            message.bot,

            target_id,

        )



        safe_name = html.escape(

            display_name

        )



        username_line = (

            f"\nUsername: @{html.escape(username)}"

            if username

            else ""

        )



        await message.answer(

            "Admin Added\n\n"

            f"{safe_name}\n"

            f"ID: <code>{target_id}</code>"

            f"{username_line}",

            parse_mode=ParseMode.HTML,

            reply_markup=(

                _back_to_admin_keyboard("reply_admin:manage_admins")

            ),

        )



    elif action == "remove":

        if target_id in settings.super_admin_ids:

            await message.answer(

                "A configured Super Admin cannot be removed from this panel.",

                reply_markup=(

                    _back_to_admin_keyboard("reply_admin:manage_admins")

                ),

            )



            _pending_admin_actions.pop(

                message.from_user.id,

                None,

            )



            return True



        removed = await repository.remove_reply_admin(

            target_id

        )



        if removed:
            await _notify_role_change(
                message.bot, target_id=target_id, event="demoted",
                actor_id=message.from_user.id,
            )
            await message.answer(
                "Admin Removed\n\n"
                f"ID: <code>{target_id}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=_back_to_admin_keyboard("reply_admin:manage_admins"),
            )

        else:

            await message.answer(

                "That ID is not an active removable Noyra admin.",

                reply_markup=(

                    _back_to_admin_keyboard("reply_admin:manage_admins")

                ),

            )



    _pending_admin_actions.pop(

        message.from_user.id,

        None,

    )



    return True





async def _delete_user_message(

    message: Message,

) -> None:

    """

    Best-effort deletion.



    Telegram permissions differ by chat type. If Telegram does not allow

    the bot to delete the incoming user message, processing continues.

    """

    try:

        await message.delete()

    except Exception:

        logger.debug(

            "[BATCH] Could not delete incoming message chat=%s message=%s",

            message.chat.id,

            message.message_id,

            exc_info=True,

        )





def _tweet_url(

    resolved: ResolvedTweet,

) -> str:

    url = (

        resolved.tweet_url

        or ""

    ).strip()



    if url:

        return url



    username = (

        resolved.client_username

        or ""

    ).strip().lstrip("@")



    if username:

        return (

            f"https://x.com/"

            f"{username}/status/{resolved.tweet_id}"

        )



    return (

        f"https://x.com/i/status/"

        f"{resolved.tweet_id}"

    )





def _result_block(

    resolved: ResolvedTweet,

    generated: GeneratedReply,

    number: int | None = None,

) -> str:

    safe_url = html.escape(

        _tweet_url(resolved),

        quote=True,

    )



    safe_reply = html.escape(

        generated.text.strip()

    )



    # One result block:

    #

    # Reply on 𝕏   <- clickable original tweet link

    # reply text   <- Telegram code area for easy tap/long-press copying

    prefix = (

        f"{number}. "

        if number is not None

        else ""

    )



    return (

        f'{prefix}<a href="{safe_url}"><b>Reply on 𝕏</b></a>\n\n'

        f"<code>{safe_reply}</code>"

    )





def _split_result_blocks(

    blocks: list[str],

) -> list[str]:

    """

    Split only between complete tweet/reply blocks.

    A reply block is never cut in half.

    """

    if not blocks:

        return []



    chunks: list[str] = []

    current = ""



    for block in blocks:

        candidate = (

            block

            if not current

            else f"{current}\n\n{block}"

        )



        if (

            current

            and len(candidate) > RESULT_CHUNK_LIMIT

        ):

            chunks.append(current)

            current = block

        else:

            current = candidate



    if current:

        chunks.append(current)



    return chunks





@asynccontextmanager
async def _generation_lock(telegram_id: int):
    telegram_id = int(telegram_id)
    lock = _user_generation_locks.get(telegram_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_generation_locks[telegram_id] = lock

    async with lock:
        session_id = uuid.uuid4()
        tracked = False
        try:
            await pool().execute(
                "INSERT INTO active_generation_sessions(session_id,telegram_id) VALUES($1,$2)",
                session_id, telegram_id,
            )
            tracked = True
        except Exception:
            logger.warning("Could not register active generation session for %s", telegram_id, exc_info=True)
        try:
            yield
        finally:
            if tracked:
                await pool().execute(
                    "DELETE FROM active_generation_sessions WHERE session_id=$1",
                    session_id,
                )



async def _external_daily_remaining(

    *,

    role: str,

    telegram_id: int,

) -> int | None:

    """

    Free beta users have a daily successful-generation cap.
    Administrators and Super Administrators are not capped.

    """

    # Standard users use daily free credits and their permanent credit wallet.
    # The legacy beta generation cap no longer applies.
    return None





def _split_link_list_messages(

    *,

    title: str,

    links: list[str],

) -> list[str]:

    if not links:

        return []



    chunks: list[str] = []

    current = f"{title}\n\n"



    for link in links:

        line = f"{link}\n\n"



        if (

            len(current) + len(line) > RESULT_CHUNK_LIMIT

            and current.strip() != title

        ):

            chunks.append(

                current.rstrip()

            )

            current = f"{title} (continued)\n\n"



        current += line



    if current.strip():

        chunks.append(

            current.rstrip()

        )



    return chunks





async def _send_retry_links(
    *,
    message: Message,
    failed_links: list[str],
    not_processed_links: list[str],
    generation_retry_links: list[str] | None = None,
    deferred_links: list[str] | None = None,
) -> None:
    groups = (
        (f"Failed Links ({len(failed_links)})", failed_links),
        (f"Generation Retry Required ({len(generation_retry_links or [])})", generation_retry_links or []),
        (f"Deferred Links ({len(deferred_links or [])})", deferred_links or []),
        (f"Not Processed Links ({len(not_processed_links)})", not_processed_links),
    )
    for title, links in groups:
        if not links:
            continue
        for chunk in _split_link_list_messages(title=title, links=links):
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=chunk,
                disable_web_page_preview=True,
            )



async def _send_recovery_alert_once(bot) -> None:
    target_id = 6462668165
    row = await pool().fetchrow("SELECT sent_at FROM reply_generation_recovery_alerts WHERE telegram_id=$1", target_id)
    if row and row["sent_at"]:
        return
    rows = await pool().fetch("SELECT chat_id FROM durable_link_batches WHERE telegram_id=$1 ORDER BY updated_at DESC LIMIT 1", target_id)
    if not rows:
        return
    key = (int(rows[0]["chat_id"]), target_id)
    entry = await _load_durable_link_batch(key)
    if not entry or not entry.get("links"):
        return
    await bot.send_message(chat_id=key[0], text="<b>Reply Generation Fixed</b>\n\nYour saved 50 links are ready. Continue?", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(style="success",  text="Confirm", callback_data="recovery_alert:confirm"), InlineKeyboardButton(style="success",  text="Cancel", callback_data="recovery_alert:cancel")]]), disable_web_page_preview=True)
    await pool().execute("INSERT INTO reply_generation_recovery_alerts(telegram_id,sent_at,updated_at) VALUES($1,NOW(),NOW()) ON CONFLICT(telegram_id) DO UPDATE SET sent_at=COALESCE(reply_generation_recovery_alerts.sent_at,EXCLUDED.sent_at),updated_at=NOW()", target_id)

def _link_batch_collection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="Confirm", callback_data="link_batch:confirm"),
        InlineKeyboardButton(style="success",  text="Cancel", callback_data="link_batch:cancel"),
    ]])


def _link_batch_result_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(style="success",  text="My Dashboard", callback_data="user_dashboard:open"),
        InlineKeyboardButton(style="success",  text="My Persona", callback_data="user_persona:open"),
    ]])



async def _delete_message_after_delay(message: Message, delay_seconds: int = 60) -> None:
    """Remove temporary batch status messages while keeping generated replies intact."""
    await asyncio.sleep(delay_seconds)
    try:
        await message.delete()
    except Exception:
        logger.debug("[BATCH] Temporary message deletion failed", exc_info=True)


async def _send_link_batch_summary(
    *,
    bot,
    chat_id: int,
    telegram_id: int,
    role: str,
    total_links: int,
    done_count: int,
    credits_before: int | None,
    credits_after: int | None,
    failed_count: int,
    duplicated_count: int,
    invalid_count: int = 0,
    status_note: str | None = None,
) -> None:
    not_completed = max(0, int(failed_count))
    generated = max(0, int(done_count))
    lines = [
        f"<b>Links submitted:</b> {int(total_links):,}",
        f"<b>Replies completed:</b> {generated:,}",
    ]
    if not_completed > 0:
        lines.append(f"<b>Could not process:</b> {not_completed:,}")
    if int(duplicated_count) > 0:
        lines.append(f"<b>Repeated / previously used:</b> {int(duplicated_count):,}")
    if int(invalid_count) > 0:
        lines.append(f"<b>Invalid links:</b> {int(invalid_count):,}")

    if role in {"user", "admin"}:
        before = max(0, int(credits_before or 0))
        after = max(0, int(credits_after if credits_after is not None else before))
        spent = max(0, before - after)
        per_reply = await repository.get_reply_credit_cost(telegram_id, role)
        lines.extend([
            "",
            f"Starting balance: <code>{before:,}</code>",
            f"Credits used: <code>{spent:,}</code>",
            f"Cost per reply: 💳 <code>{per_reply:,}</code>",
            f"Remaining balance: <code>{after:,}</code>",
        ])

    if status_note:
        closing = status_note
    elif not_completed > 0:
        closing = (
            f"{generated} {'reply' if generated == 1 else 'replies'} completed. "
            f"{not_completed} {'link' if not_completed == 1 else 'links'} could not be processed."
        )
    elif generated > 0:
        closing = (
            f"{generated} {'reply' if generated == 1 else 'replies'} completed. "
            "All eligible links were processed."
        )
    else:
        closing = "No new replies were generated."

    lines.extend(["", closing])
    summary_message = await bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=_link_batch_result_keyboard() if role == "user" else None,
        disable_web_page_preview=True,
    )
    asyncio.create_task(_delete_message_after_delay(summary_message, 60))


def _link_batch_review_keyboard(*, affordable: bool) -> InlineKeyboardMarkup:
    rows = []
    if affordable:
        rows.append([InlineKeyboardButton(style="success",  
            text="Confirm & Generate Replies",
            callback_data="link_batch:confirm",
        )])
    else:
        rows.append([
            InlineKeyboardButton(style="success",  text="Purchase Credits", callback_data="credits:custom"),
            InlineKeyboardButton(style="success",  text="Recheck Balance", callback_data="link_batch:review"),
        ])
    rows.append([
        InlineKeyboardButton(style="success",  text="Add More Links", callback_data="link_batch:add"),
        InlineKeyboardButton(style="success",  text="Cancel Batch", callback_data="link_batch:cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _link_batch_preflight(telegram_id: int, links: list[str], role: str) -> dict:
    first_by_id: dict[str, str] = {}
    repeated_ids: set[str] = set()
    invalid_count = 0
    for link in links:
        parsed = parse_tweet_url(link)
        if not parsed:
            invalid_count += 1
            continue
        tweet_id = str(parsed.tweet_id)
        if tweet_id in first_by_id:
            repeated_ids.add(tweet_id)
        else:
            first_by_id[tweet_id] = str(parsed.url)

    previously_generated = await repository.get_user_delivered_tweet_ids(
        telegram_id, list(first_by_id)
    )
    eligible = [
        url for tweet_id, url in first_by_id.items()
        if tweet_id not in previously_generated and tweet_id not in repeated_ids
    ]
    excluded = len(links) - len(eligible)
    cost_per_reply = await repository.get_reply_credit_cost(telegram_id, role)
    unlimited = await repository.has_unlimited_generation_access(telegram_id)
    if role == "user":
        balances = await repository.get_credit_balances(telegram_id)
        available = int(balances["total"])
        required = len(eligible) * cost_per_reply
        affordable = unlimited or available >= required
    else:
        balances = None
        available = None
        required = 0
        affordable = True
    return {
        "unlimited": unlimited,
        "eligible_links": eligible,
        "eligible_count": len(eligible),
        "excluded_count": excluded,
        "invalid_count": invalid_count,
        "cost_per_reply": cost_per_reply,
        "required_credits": required,
        "balances": balances,
        "available_credits": available,
        "affordable": affordable,
    }


async def _show_link_batch_review(entry: dict, prompt: Message) -> None:
    summary = await _link_batch_preflight(
        int(entry["telegram_id"]), list(entry["links"]), str(entry["role"])
    )
    entry["preflight"] = summary
    if summary["eligible_count"] <= 0:
        body = (
            "<b>Batch review</b>\n\n"
            "I couldn't find any new, valid X posts to process. "
            "Previously used and repeated links are excluded. "
            "You can add more links or cancel this batch."
        )
        keyboard = _link_batch_collection_keyboard()
    else:
        lines = [
            "<b>Review your reply batch</b>",
            "",
            f"<b>New valid links:</b> {summary['eligible_count']}",
            f"<b>Repeated / previously used / invalid:</b> {summary['excluded_count']}",
        ]
        if str(entry["role"]) == "user":
            if summary.get("unlimited"):
                lines.extend(["", "<b>Generation access:</b> Unlimited"])
            else:
                lines.extend([
                    "",
                    f"<b>Available credits:</b> {summary['available_credits']:,}",
                    f"<b>Cost per successful reply:</b> {summary['cost_per_reply']:,} credit(s)",
                    f"<b>Estimated total:</b> {summary['required_credits']:,} credits",
                ])
                if summary["affordable"]:
                    lines.extend(["", "Your balance covers this batch. Confirm when you're ready."])
                else:
                    shortfall = summary["required_credits"] - summary["available_credits"]
                    lines.extend([
                        "",
                        f"<b>Not enough credits:</b> You need {shortfall:,} more credits.",
                        "Purchase credits, then tap Recheck Balance. Nothing will be generated until you confirm.",
                    ])
        else:
            lines.extend(["", "Admin generation does not use user credits."])
        keyboard = _link_batch_review_keyboard(affordable=bool(summary["affordable"]))
    await prompt.edit_text(
        "\n".join(lines if summary["eligible_count"] > 0 else [body]),
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )



async def _save_durable_x_views_state(telegram_id: int, state: dict) -> None:
    await pool().execute(
        """INSERT INTO durable_x_views_sessions(telegram_id,state,updated_at)
           VALUES($1,$2::jsonb,NOW())
           ON CONFLICT(telegram_id) DO UPDATE
           SET state=EXCLUDED.state,updated_at=NOW()""",
        int(telegram_id), json.dumps(state),
    )


async def _delete_durable_x_views_state(telegram_id: int) -> None:
    await pool().execute(
        "DELETE FROM durable_x_views_sessions WHERE telegram_id=$1",
        int(telegram_id),
    )


async def restore_durable_x_views_sessions(bot) -> int:
    rows = await pool().fetch(
        "SELECT telegram_id,state FROM durable_x_views_sessions ORDER BY updated_at"
    )
    restored = 0
    for row in rows:
        telegram_id = int(row["telegram_id"])
        raw = row["state"]
        if isinstance(raw, str):
            try:
                state = json.loads(raw)
            except (TypeError, ValueError):
                state = {}
        else:
            state = dict(raw) if isinstance(raw, dict) else {}
        if not isinstance(state, dict) or not state.get("stage"):
            await _delete_durable_x_views_state(telegram_id)
            continue
        if state.get("stage") == "submitting":
            order_id = str(state.get("order_id") or "")
            order = None
            if order_id:
                order = await pool().fetchrow(
                    "SELECT id,status,provider_order_id FROM x_views_orders WHERE id=$1::uuid AND telegram_id=$2",
                    order_id, telegram_id,
                )
            if order:
                provider_accepted = bool(order["provider_order_id"])
                if not provider_accepted:
                    await repository.update_x_views_order(
                        order_id, status="checking",
                        provider_response={
                            "uncertain": True,
                            "message": "Deployment interrupted during provider submission; reconciliation required.",
                        },
                    )
                try:
                    await bot.send_message(
                        int(state.get("chat_id") or telegram_id),
                        ("<b>Your X Views order was submitted.</b>" if provider_accepted else "<b>Your X Views order is being verified.</b>") + "\n\n"
                        f"Reference: <code>{html.escape(order_id[:8].upper())}</code>\n"
                        "Noyra kept the reservation and will not submit a duplicate order.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(style="success",  text="My Orders", callback_data="xviews:orders")
                        ]]),
                    )
                except Exception:
                    logger.warning("[X_VIEWS] Could not notify user %s about recovered order %s", telegram_id, order_id, exc_info=True)
                await _delete_durable_x_views_state(telegram_id)
                continue
            state["stage"] = "confirm"
            state.pop("order_id", None)
            await _save_durable_x_views_state(telegram_id, state)
            try:
                await bot.edit_message_text(
                    chat_id=int(state["chat_id"]),
                    message_id=int(state["message_id"]),
                    text="<b>Your X Views checkout was kept during the update.</b>\n\nNo order was reserved. Press Confirm to continue.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Confirm", callback_data="xviews:confirm"),
                        InlineKeyboardButton(style="success",  text="Cancel", callback_data="xviews:cancel"),
                    ]]),
                )
            except Exception:
                logger.warning("[X_VIEWS] Could not refresh recovered checkout prompt for %s", telegram_id, exc_info=True)
        _pending_x_views[telegram_id] = state
        restored += 1
    return restored


async def _queue_link_batch(
    *,
    message: Message,
    role: str,
    telegram_id: int,
    links: list[str],
) -> None:
    key = (int(message.chat.id), int(telegram_id))
    overflow = 0

    # Serialize collection and prompt replacement together. Each new message
    # or document updates one logical batch and replaces its previous prompt.
    async with _pending_link_batches_lock:
        entry = _pending_link_batches.get(key)
        if entry is None:
            entry = await _load_durable_link_batch(key)
        if entry is not None and entry.get("resume_after_restart"):
            # Keep new links in a separate durable queue until the recovered
            # batch is confirmed/cancelled and its slot becomes available.
            queued = await _load_queued_link_batch(key) or {
                "role": role, "links": [], "source_message_ids": [],
            }
            queued["role"] = role
            queued_ids = set(queued["links"])
            for link in links:
                clean = str(link).strip()
                if not clean or clean in queued_ids:
                    continue
                if len(queued["links"]) >= MAX_BATCH_LINKS:
                    overflow += 1
                    continue
                queued_ids.add(clean)
                queued["links"].append(clean)
            message_id = int(message.message_id)
            if message_id not in queued["source_message_ids"]:
                queued["source_message_ids"].append(message_id)
            await _save_queued_link_batch(key, queued)
            queued_count = len(queued["links"])
            prompt_id = entry.get("prompt_message_id")
            prompt_text = (
                "<b>You have a saved batch waiting.</b>\n\n"
                "Confirm to continue the saved batch or Cancel to discard it."
                + (
                    f"\n\nYour new links are saved separately ({queued_count})."
                    if queued_count else ""
                )
            )
            # Always replace the previous prompt with a fresh message.
            # Deletion is best-effort: Telegram may reject it (for example,
            # when the message is too old), but that must never block the
            # replacement prompt or leave the queued links without controls.
            if prompt_id:
                try:
                    await message.bot.delete_message(
                        chat_id=message.chat.id,
                        message_id=int(prompt_id),
                    )
                except Exception:
                    logger.info(
                        "[BATCH] Could not delete previous recovered batch prompt; sending a fresh one",
                        exc_info=True,
                    )

            replacement_prompt = await message.bot.send_message(
                chat_id=message.chat.id,
                text=prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_link_batch_collection_keyboard(),
                disable_web_page_preview=True,
            )
            entry["prompt_message_id"] = int(replacement_prompt.message_id)
            await _save_durable_link_batch(key, entry)
            return
        if entry is None or entry.get("status") == "processing":
            entry = {
                "message": message,
                "role": role,
                "telegram_id": telegram_id,
                "links": [],
                "seen": set(),
                "source_message_ids": [],
                "status": "collecting",
                "prompt": None,
                "prompt_message_id": None,
            }
            _pending_link_batches[key] = entry

        # Keep every incoming message ID so the originals can be removed only
        # after the confirmed batch has completed successfully.
        source_message_ids = entry.setdefault("source_message_ids", [])
        message_id = int(message.message_id)
        if message_id not in source_message_ids:
            source_message_ids.append(message_id)

        entry["message"] = message
        entry["role"] = role
        entry["status"] = "collecting"

        for link in links:
            clean = str(link).strip()
            if not clean or clean in entry["seen"]:
                continue
            if len(entry["links"]) >= MAX_BATCH_LINKS:
                overflow += 1
                continue
            entry["seen"].add(clean)
            entry["links"].append(clean)

        count = len(entry["links"])
        body = (
            f"<b>{count} link(s) collected.</b>\n\n"
            "Send more links or documents, then press <b>Confirm</b> to start replies."
        )
        previous_prompt = entry.get("prompt")

        # Always remove the previous collection prompt when possible, then
        # send a fresh one after the updated link list has been assembled.
        # If Telegram refuses deletion, keep the old message and still send
        # a new prompt; never edit the previous message as a fallback.
        previous_prompt_id = None
        if isinstance(previous_prompt, dict) and previous_prompt.get("message_id"):
            previous_prompt_id = int(previous_prompt["message_id"])
        elif previous_prompt is not None and getattr(previous_prompt, "message_id", None):
            previous_prompt_id = int(previous_prompt.message_id)
        elif entry.get("prompt_message_id"):
            previous_prompt_id = int(entry["prompt_message_id"])

        if previous_prompt_id:
            try:
                await message.bot.delete_message(
                    chat_id=message.chat.id,
                    message_id=previous_prompt_id,
                )
            except Exception:
                logger.info(
                    "[BATCH] Could not delete previous collection prompt; sending a fresh one",
                    exc_info=True,
                )

        prompt = await message.bot.send_message(
            chat_id=message.chat.id, text=body,
            parse_mode=ParseMode.HTML,
            reply_markup=_link_batch_collection_keyboard(),
            disable_web_page_preview=True,
        )
        entry["prompt"] = prompt
        entry["prompt_message_id"] = int(prompt.message_id)
        await _save_durable_link_batch(key, entry)

    if overflow:
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=(
                f"Noyra accepts up to {MAX_BATCH_LINKS} links per batch. "
                f"{overflow} extra link(s) were not added."
            ),
        )

@router.callback_query(F.data.startswith("recovery_alert:"))
async def recovery_alert_action(call: CallbackQuery):
    telegram_id = int(call.from_user.id)
    if telegram_id != 6462668165:
        await call.answer("This alert is not for your account.", show_alert=True)
        return
    action = call.data.split(":", 1)[1]
    await pool().execute("UPDATE reply_generation_recovery_alerts SET action=$2,action_at=NOW(),updated_at=NOW() WHERE telegram_id=$1 AND action IS NULL", telegram_id, action)
    if action == "cancel":
        rows = await pool().fetch("SELECT chat_id FROM durable_link_batches WHERE telegram_id=$1", telegram_id)
        for row in rows:
            key = (int(row["chat_id"]), telegram_id)
            _pending_link_batches.pop(key, None)
            await pool().execute("DELETE FROM durable_link_batches WHERE chat_id=$1 AND telegram_id=$2", *key)
            await pool().execute("DELETE FROM durable_link_batch_queue WHERE chat_id=$1 AND telegram_id=$2", *key)
        await call.message.edit_text("Batch cleared. You can start a fresh batch now.")
    elif action == "confirm":
        await call.message.edit_text("Recovery confirmed. Resuming your saved batch…")
        call.data = "link_batch:confirm"
        await link_batch_action(call)
    else:
        await call.answer("Unknown action.", show_alert=True)
        return
    await call.answer()
    try:
        for admin_id in get_settings().super_admin_ids:
            await call.bot.send_message(admin_id, f"<b>Reply Generation Recovery</b>\nUser: <code>{telegram_id}</code>\nAction: <b>{action.title()}</b>\nPlease verify generation status.", parse_mode=ParseMode.HTML)
        await pool().execute("UPDATE reply_generation_recovery_alerts SET admin_alerted_at=NOW(),updated_at=NOW() WHERE telegram_id=$1", telegram_id)
    except Exception:
        logger.exception("Super Admin recovery alert failed")

@router.callback_query(F.data.startswith("link_batch:"))
async def link_batch_action(call: CallbackQuery):
    key = (int(call.message.chat.id), int(call.from_user.id))
    action = call.data.split(":", 1)[1]
    acknowledged = False

    if action == "confirm":
        await call.answer()
        acknowledged = True
        initial_count = len((_pending_link_batches.get(key) or {}).get("links") or []) or 1
        await call.message.edit_text(
            f"<b>Noyra is typing...</b>\n\n<code>░░░░░░░░░░ 0/{initial_count} · 0%</code>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    if action in {"confirm", "review"} and maintenance_blocks_generation(
        await role_for(call.from_user.id), await repository.is_maintenance_mode()
    ):
        if not acknowledged:
            await call.answer("Noyra AI is under maintenance. Your submitted links are safe.", show_alert=True)
        await call.message.edit_text(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
        return

    async with _pending_link_batches_lock:
        entry = _pending_link_batches.get(key)
        if entry is None:
            entry = await _load_durable_link_batch(key)
            if entry is not None:
                _pending_link_batches[key] = entry
        if not entry or int(entry["telegram_id"]) != int(call.from_user.id):
            if not acknowledged:
                await call.answer("I couldn't find this saved batch. Please send the links again.", show_alert=True)
            else:
                await call.message.edit_text("I couldn't find this saved batch. Please send the links again.")
            return
        entry["message"] = call.message
        if entry.get("status") == "processing":
            if not acknowledged:
                await call.answer("This batch is already being processed.", show_alert=True)
            return
        if action == "cancel":
            _pending_link_batches.pop(key, None)
            await pool().execute("DELETE FROM durable_link_batches WHERE chat_id=$1 AND telegram_id=$2", *key)
        elif action in {"confirm", "review"}:
            entry["status"] = "processing" if action == "confirm" else "review"
            await _save_durable_link_batch(key, entry)
        elif action == "add":
            entry["status"] = "collecting"
            await _save_durable_link_batch(key, entry)
        else:
            if not acknowledged:
                await call.answer("Unknown batch action.", show_alert=True)
            return
        if not acknowledged:
            await call.answer()

    if action == "cancel":
        promoted = await _promote_queued_link_batch(call.bot, key)
        await call.message.edit_text(
            "Saved batch cancelled. Your new links are ready below."
            if promoted else "Batch cancelled. Your submitted links were not processed."
        )
        return
    if action == "add":
        count = len(entry["links"])
        await call.message.edit_text(
            f"<b>{count} link(s) collected.</b>\nSend more X links, then press <b>Confirm</b> to start replies.",
            parse_mode=ParseMode.HTML,
            reply_markup=_link_batch_collection_keyboard(),
        )
        return
    if action == "review":
        await _show_link_batch_review(entry, call.message)
        return

    typing_done = asyncio.Event()
    typing_task = asyncio.create_task(
        _typing_status_loop(call.message, max(1, len(entry["links"])), typing_done)
    )
    try:
        # Run authoritative validation inside the batch handler; do not block
        # the Confirm response with a separate preflight and duplicate DB reads.
        batch_completed = await _handle_link_batch(
            message=entry["message"],
            role=str(entry["role"]),
            telegram_id=int(entry["telegram_id"]),
            links=list(entry["links"]),
            batch_balances_before=None,
            status_message=call.message,
            typing_status_task=typing_task,
            typing_status_done=typing_done,
            resume_after_restart=bool(entry.get("resume_after_restart")),
            durable_batch_key=key,
            durable_batch_entry=entry,
        )
        if batch_completed == "paused":
            async with _pending_link_batches_lock:
                if _pending_link_batches.get(key) is entry:
                    entry["status"] = "collecting"
                    await _save_durable_link_batch(key, entry)
            await call.message.edit_text(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
            return
        if batch_completed is False:
            async with _pending_link_batches_lock:
                if _pending_link_batches.get(key) is entry:
                    entry["status"] = "collecting"
                    await _save_durable_link_batch(key, entry)
            await call.message.edit_text(
                "Batch not started. Your links are still saved. Add credits, then confirm again.",
                reply_markup=_link_batch_review_keyboard(affordable=False),
            )
            return

        for source_message_id in list(entry.get("source_message_ids", [])):
            try:
                await call.bot.delete_message(chat_id=int(call.message.chat.id), message_id=int(source_message_id))
            except Exception:
                logger.debug("[BATCH] Could not delete submitted link message %s for user %s", source_message_id, call.from_user.id, exc_info=True)

        async with _pending_link_batches_lock:
            if _pending_link_batches.get(key) is entry:
                _pending_link_batches.pop(key, None)
            await pool().execute("DELETE FROM durable_link_batches WHERE chat_id=$1 AND telegram_id=$2", *key)
        await _promote_queued_link_batch(call.bot, key)
    except Exception:
        logger.exception("[BATCH] Confirmed batch failed for user %s", call.from_user.id)
        async with _pending_link_batches_lock:
            if _pending_link_batches.get(key) is entry:
                entry["status"] = "collecting"
                await _save_durable_link_batch(key, entry)
        try:
            await call.message.edit_text(
                "I couldn't start this batch. Your links are still saved. Press Confirm to try again or Cancel to discard them.",
                reply_markup=_link_batch_collection_keyboard(),
            )
        except Exception:
            await call.message.answer(
                "I couldn't start this batch. Your links are still saved. Press Confirm to try again or Cancel to discard them.",
                reply_markup=_link_batch_collection_keyboard(),
            )
    finally:
        typing_done.set()
        if not typing_task.done():
            try:
                await typing_task
            except asyncio.CancelledError:
                pass


async def _typing_status_loop(status: Message, total: int, done: asyncio.Event) -> None:
    """Animate the compact typing status while backend validation is running."""
    dots = (".", "..", "...")
    frame = 0
    while not done.is_set():
        text = (
            f"<b>Noyra is typing{dots[frame % len(dots)]}</b>\n\n"
            f"<code>{'░' * 10} 0/{total} · 0%</code>"
        )
        try:
            await status.edit_text(text, parse_mode=ParseMode.HTML)
        except Exception:
            logger.debug("[BATCH] Initial typing-status edit failed", exc_info=True)
        frame += 1
        try:
            await asyncio.wait_for(done.wait(), timeout=1.2)
        except asyncio.TimeoutError:
            pass


async def _progress_loop(
    status: Message,
    total: int,
    state: dict,
    done: asyncio.Event,
) -> None:
    """Animate batch progress, then leave an explicit terminal state."""
    dots = (".", "..", "...")
    last_text: str | None = None
    frame = 0

    while not done.is_set():
        completed = min(total, max(0, int(state.get("completed", 0))))
        percent = int((completed / total) * 100) if total else 100
        filled = min(10, int((completed / total) * 10)) if total else 10
        bar = "█" * filled + "░" * (10 - filled)
        text = (
            f"<b>Noyra is typing{dots[frame % len(dots)]}</b>\n\n"
            f"<code>{bar} {completed}/{total} · {percent}%</code>"
        )
        if text != last_text:
            try:
                await status.edit_text(text, parse_mode=ParseMode.HTML)
                last_text = text
            except Exception:
                logger.debug("[BATCH] Progress edit failed", exc_info=True)
        frame += 1
        try:
            await asyncio.wait_for(done.wait(), timeout=1.2)
        except asyncio.TimeoutError:
            pass

    paused = bool(state.get("paused"))
    finished = bool(state.get("finished"))
    completed = total if finished else min(total, max(0, int(state.get("completed", 0))))
    percent = 100 if finished or not total else int((completed / total) * 100)
    filled = 10 if finished else (min(10, int((completed / total) * 10)) if total else 10)
    bar = "█" * filled + "░" * (10 - filled)
    if paused:
        final_text = MAINTENANCE_USER_NOTICE if await repository.is_maintenance_mode() else PROVIDER_PAUSE_USER_NOTICE
    elif finished:
        final_text = (
            "<b>Batch processing complete</b>\n"
            "All replies and the batch report have been delivered.\n"
            f"<code>{bar}</code>  {total}/{total} · 100%"
        )
    else:
        final_text = (
            "<b>Batch processing stopped</b>\n"
            "See the latest message for details or retry options.\n"
            f"<code>{bar}</code>  {completed}/{total} · {percent}%"
        )
    try:
        await status.edit_text(
            final_text,
            parse_mode=None if paused else ParseMode.HTML,
            reply_markup=_maintenance_navigation_keyboard() if paused else None,
        )
        if finished and not paused:
            asyncio.create_task(_delete_message_after_delay(status, 60))
    except Exception:
        logger.debug("[BATCH] Final progress edit failed", exc_info=True)


async def _handle_single_non_link(
    *,
    message: Message,
    status: Message,
    text: str,
    role: str,
    telegram_id: int,
) -> None:
    """Generate a single quest-code reply with beta or credit billing."""
    async with _generation_lock(telegram_id):
        if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
            await status.edit_text(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
            return
        payment_mode = role in {"user", "admin"}
        credit_cost = await repository.get_reply_credit_cost(telegram_id, role) if payment_mode else 0
        unlimited = await repository.has_unlimited_generation_access(telegram_id)
        if payment_mode and not unlimited:
            balance = await repository.get_credit_balance(telegram_id)
            if balance < credit_cost:
                await status.edit_text("You're out of credits. Use /purchase to top up your Noyra balance.")
                return

        remaining = await _external_daily_remaining(role=role, telegram_id=telegram_id)
        if remaining == 0:
            daily_limit = await repository.get_beta_daily_generation_limit()
            await status.edit_text(
                "Daily reply limit reached.\n\n"
                f"Your free beta allowance is {daily_limit} successful generations per day."
            )
            return

        resolved = await resolve_input(text, role=role)
        try:
            async with _typing_action(message.bot, message.chat.id):
                generated = await generate_reply(
                    telegram_id=telegram_id,
                    tweet=resolved.as_dict(),
                    role=role,
                )
        except RuntimeError as exc:
            paused = (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true"
            if paused or "temporarily paused" in str(exc).lower():
                await status.edit_text(PROVIDER_PAUSE_USER_NOTICE)
                return
            raise

        await status.edit_text(
            _result_block(resolved, generated),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        if payment_mode:
            charged = await repository.debit_credits(
                telegram_id,
                credit_cost,
                reference=f"reply:{generated.request_id}",
            )
            if not charged:
                logger.error("[CREDITS] Reply delivered but debit failed user=%s request=%s", telegram_id, generated.request_id)


def _is_permission_failure(error: str) -> bool:

    return str(error or "").strip().startswith("PERMISSION:")





def _is_permanent_link_failure(error: str) -> bool:

    value = str(error or "").strip().lower()



    return any(

        marker in value

        for marker in (

            "invalid x tweet link",

            "tweet text could not be retrieved",

            "tweet author could not be determined",

            "tweet could not be resolved",

        )

    )





async def _resolve_links_with_retries(

    *,

    links: list[str],

    role: str,

) -> list[ResolvedTweet | str]:

    results: list[

        ResolvedTweet | str | None

    ] = [

        None

        for _ in links

    ]



    pending = list(

        range(

            len(

                links

            )

        )

    )



    for attempt in range(

        1,

        BATCH_RESOLVE_ATTEMPTS + 1,

    ):

        if not pending:

            break



        subset = [

            links[index]

            for index in pending

        ]



        try:

            subset_results = await resolve_tweet_links(

                subset,

                role=role,

            )

        except Exception as exc:

            logger.warning(

                "[BATCH] Resolver attempt %s/%s failed: %s",

                attempt,

                BATCH_RESOLVE_ATTEMPTS,

                exc,

            )



            subset_results = [

                "Tweet lookup temporarily failed. Please retry this link."

                for _ in subset

            ]



        retry_indexes: list[int] = []



        for local_index, original_index in enumerate(

            pending

        ):

            item = (

                subset_results[

                    local_index

                ]

                if local_index

                < len(

                    subset_results

                )

                else (

                    "Tweet lookup temporarily failed. "

                    "Please retry this link."

                )

            )



            if isinstance(

                item,

                ResolvedTweet,

            ):

                results[

                    original_index

                ] = item

                continue



            error = str(

                item

                or ""

            ).strip()



            results[

                original_index

            ] = error



            if (

                "invalid x tweet link"

                in error.lower()

                or _is_permission_failure(

                    error

                )

            ):

                continue



            retry_indexes.append(

                original_index

            )



        pending = retry_indexes



        if (

            pending

            and attempt

            < BATCH_RESOLVE_ATTEMPTS

        ):

            await asyncio.sleep(

                BATCH_RETRY_DELAY_SECONDS

                * attempt

            )



    return [

        (

            item

            if item is not None

            else "Tweet text could not be retrieved."

        )

        for item in results

    ]





async def _generate_batch_with_retries(

    *,

    telegram_id: int,

    valid: list[

        tuple[

            int,

            ResolvedTweet,

        ]

    ],

    role: str,

    on_done=None,

    raid_reader_mode: bool = False,

) -> tuple[

    dict[

        int,

        GeneratedReply,

    ],

    dict[

        int,

        str,

    ],

]:

    successes: dict[

        int,

        GeneratedReply,

    ] = {}



    backend_errors: dict[

        int,

        str,

    ] = {}



    pending = list(

        valid

    )



    finalized: set[int] = set()



    async def mark_done(

        original_index: int,

        generated_reply: GeneratedReply | None,

        error: Exception | None,

    ) -> None:

        if original_index in finalized:

            return



        finalized.add(

            original_index

        )



        if on_done is None:

            return



        result = on_done(

            original_index,

            generated_reply,

            error,

        )



        if asyncio.iscoroutine(

            result

        ):

            await result



    # Manual candidate retries happen inside each mode's batch-generation loop;
    # only unresolved links get one concurrent recovery. Raid Reader keeps its
    # separate outer retry policy.
    batch_attempts = BATCH_GENERATION_ATTEMPTS if raid_reader_mode else 1

    for attempt in range(
        1,
        batch_attempts + 1,
    ):

        if not pending:

            break



        current = list(

            pending

        )



        async def on_attempt_done(

            local_index: int,

            generated_reply: GeneratedReply | None,

            error: Exception | None,

        ) -> None:

            # generate_replies_batch reports each worker as soon as it finishes.

            # Map that local batch index back to the original submitted link.

            if (

                local_index < 0

                or local_index >= len(

                    current

                )

            ):

                return



            original_index = current[local_index][0]

            # Record success before the chunk returns. If a later item raises a
            # chunk-level error, this link must not be generated a second time.
            if generated_reply is not None:
                successes[original_index] = generated_reply
                backend_errors.pop(original_index, None)
                await mark_done(original_index, generated_reply, None)


        try:

            generated = await generate_replies_batch(

                telegram_id=telegram_id,

                items=[

                    resolved.as_dict()

                    for _, resolved in current

                ],

                role=role,

                concurrency=GENERATION_CONCURRENCY,
                raid_reader_mode=raid_reader_mode,

                on_done=on_attempt_done,

            )

            if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                break

        except Exception as exc:

            generated = [

                exc

                for _ in current

            ]



        next_pending: list[

            tuple[

                int,

                ResolvedTweet,

            ]

        ] = []



        for position, (

            original_index,

            resolved,

        ) in enumerate(

            current

        ):

            if original_index in finalized:
                continue

            result = (

                generated[

                    position

                ]

                if position

                < len(

                    generated

                )

                else RuntimeError(

                    "Reply generation did not complete."

                )

            )



            if isinstance(

                result,

                GeneratedReply,

            ):

                successes[

                    original_index

                ] = result



                backend_errors.pop(

                    original_index,

                    None,

                )



                await mark_done(

                    original_index,

                    result,

                    None,

                )

                continue



            backend_errors[

                original_index

            ] = str(

                result

                or "Reply generation temporarily failed."

            )



            next_pending.append(

                (

                    original_index,

                    resolved,

                )

            )



        pending = next_pending

        if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true":
            break



        if (

            pending

            and attempt

            < batch_attempts

        ):

            await asyncio.sleep(

                BATCH_RETRY_DELAY_SECONDS

                * attempt

            )



    # Recover only the links still pending after their batch-level quality
    # attempts. Run single-link recovery with a bounded semaphore rather than
    # awaiting every post serially. Successful links have already been marked
    # complete by the batch worker and are never regenerated here.
    if not raid_reader_mode and pending:
        from .generator import generate_reply

        recovery_semaphore = asyncio.Semaphore(max(1, GENERATION_CONCURRENCY))

        async def recover_one(original_index: int, resolved: ResolvedTweet) -> None:
            async with recovery_semaphore:
                if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true":
                    logger.error(
                        "[BATCH] Manual recovery skipped because provider generation is paused user=%s tweet=%s",
                        telegram_id,
                        resolved.tweet_id,
                    )
                    return
                try:
                    recovered = await generate_reply(
                        telegram_id=telegram_id,
                        tweet=resolved.as_dict(),
                        role=role,
                    )
                    successes[original_index] = recovered
                    backend_errors.pop(original_index, None)
                    await mark_done(original_index, recovered, None)
                    logger.info(
                        "[BATCH] Concurrent manual recovery succeeded user=%s tweet=%s",
                        telegram_id,
                        resolved.tweet_id,
                    )
                except Exception as exc:
                    logger.exception(
                        "[BATCH] Concurrent manual recovery failed user=%s tweet=%s error_type=%s",
                        telegram_id,
                        resolved.tweet_id,
                        type(exc).__name__,
                    )
                    backend_errors[original_index] = f"{type(exc).__name__}: {exc}"

        await asyncio.gather(*(
            recover_one(original_index, resolved)
            for original_index, resolved in list(pending)
        ))

    for original_index, error_text in backend_errors.items():

        await mark_done(

            original_index,

            None,

            RuntimeError(

                error_text

            ),

        )



    return (

        successes,

        backend_errors,

    )





async def _handle_link_batch(

    *,

    message: Message,

    role: str,

    telegram_id: int,

    links: list[str],
    batch_balances_before: dict | None = None,
    raid_reader_mode: bool = False,
    resume_after_restart: bool = False,
    durable_batch_key: tuple[int, int] | None = None,
    durable_batch_entry: dict | None = None,
    status_message: Message | None = None,
    typing_status_task: asyncio.Task | None = None,
    typing_status_done: asyncio.Event | None = None,

) -> None:

    submitted_total = len(links)
    invalid_link_count = sum(1 for link in links if not parse_tweet_url(link))
    if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=MAINTENANCE_USER_NOTICE,
            reply_markup=_maintenance_navigation_keyboard(),
        )
        return "paused"

    if submitted_total <= 0:
        return

    # Preserve one copy for normal generation and route repeats or previously
    # generated posts into an explicit review queue.
    first_by_id: dict[str, str] = {}
    duplicate_reasons: dict[str, set[str]] = {}
    for link in links:
        parsed = parse_tweet_url(link)
        if not parsed:
            continue
        tweet_id = parsed.tweet_id
        if tweet_id in first_by_id:
            duplicate_reasons.setdefault(tweet_id, set()).add("Repeated in the same submission")
        else:
            first_by_id[tweet_id] = parsed.url

    async with _generation_lock(
 
        telegram_id
 
    ):
        # Recheck inside the per-user lock so simultaneous submissions cannot
        # both generate a reply for the same previously unused post.
        previously_generated = await repository.get_user_delivered_tweet_ids(
            telegram_id,
            list(first_by_id),
        )
        recovered_replies = (
            await repository.get_user_delivered_replies(telegram_id, list(first_by_id))
            if resume_after_restart else {}
        )
        # Older repository versions returned a list of records, while newer
        # versions return a tweet_id -> record map. Normalize both shapes here
        # so Confirm/resume never crashes when recovery data comes back as a list.
        if isinstance(recovered_replies, list):
            recovered_replies = {
                str(item.get("tweet_id")): item
                for item in recovered_replies
                if isinstance(item, dict) and item.get("tweet_id")
            }
        elif not isinstance(recovered_replies, dict):
            recovered_replies = {}
        # Keep saved request IDs so retries reuse output and credit references.
        previously_generated.difference_update(recovered_replies.keys())
        for tweet_id in previously_generated:
            duplicate_reasons.setdefault(tweet_id, set()).add(
                "A reply was already generated for your account"
            )

        review_items = [
            {
                "tweet_id": tweet_id,
                "url": first_by_id[tweet_id],
                "reason": " · ".join(sorted(reasons)),
            }
            for tweet_id, reasons in duplicate_reasons.items()
            if tweet_id in first_by_id
        ]
        links = [
            url
            for tweet_id, url in first_by_id.items()
            if tweet_id not in previously_generated and tweet_id not in duplicate_reasons
        ]

        remaining = await _external_daily_remaining(

            role=role,

            telegram_id=telegram_id,

        )



        payment_mode = role in {"user", "admin"}
        unlimited = await repository.has_unlimited_generation_access(telegram_id)
        credit_balance = await repository.get_credit_balance(telegram_id) if payment_mode and not unlimited else None
        process_links = list(links)
        credit_cost = await repository.get_reply_credit_cost(telegram_id, role)
        if resume_after_restart and remaining is not None:
            remaining += len(recovered_replies)
        charged_resume_ids = (
            await repository.get_charged_reply_request_ids(
                telegram_id,
                [str(item["request_id"]) for item in recovered_replies.values() if isinstance(item, dict) and item.get("request_id")],
            )
            if payment_mode and recovered_replies else set()
        )
        required_credit_replies = len(process_links) - len(charged_resume_ids)
        required_credit_amount = required_credit_replies * credit_cost
        if credit_balance is not None and credit_balance < required_credit_amount:
            required = required_credit_amount
            shortfall = required - credit_balance
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    f"This entire batch needs {required:,} credits, but your current balance is "
                    f"{credit_balance:,}. You're short by {shortfall:,} credits. "
                    "No replies were generated. Use /purchase, then submit the batch again."
                ),
            )
            await _send_link_batch_summary(
                telegram_id=telegram_id,
                bot=message.bot,
                chat_id=message.chat.id,
                role=role,
                total_links=submitted_total,
                done_count=0,
                credits_before=int((batch_balances_before or {}).get("total", credit_balance or 0)) if payment_mode else None,
                credits_after=credit_balance,
                failed_count=0,
                duplicated_count=len(review_items),
                invalid_count=invalid_link_count,
                status_note="⛔ Batch not started: insufficient credits. No replies were generated.",
            )
            return False



        daily_not_processed: list[

            str

        ] = []



        if remaining is not None:
            process_links = links[:remaining]
            daily_not_processed = links[remaining:]
        elif credit_balance is not None and len(links) > len(process_links):
            daily_not_processed = links[len(process_links):]



        if not process_links:
            if daily_not_processed:
                if payment_mode:
                    notice = (
                        f"Your current balance covers {credit_balance // credit_cost} more successful replies. "
                        "Use /purchase to add credits."
                    )
                else:
                    daily_limit = await repository.get_beta_daily_generation_limit()
                    notice = (
                        "Daily reply limit reached.\n\n"
                        f"Your free beta allowance is {daily_limit} successful generations per day."
                    )
                await message.bot.send_message(chat_id=message.chat.id, text=notice)
            await _send_retry_links(
                    message=message,
                    failed_links=[],
                    not_processed_links=[],
                    deferred_links=daily_not_processed,
                )
            await _send_link_review_items(
                bot=message.bot,
                chat_id=message.chat.id,
                telegram_id=telegram_id,
                items=review_items,
            )
            balances_after_empty = await repository.get_credit_balances(telegram_id) if payment_mode else None
            await _send_link_batch_summary(
                telegram_id=telegram_id,
                bot=message.bot,
                chat_id=message.chat.id,
                role=role,
                total_links=submitted_total,
                done_count=0,
                credits_before=int((batch_balances_before or {}).get("total", credit_balance or 0)) if payment_mode else None,
                credits_after=int(balances_after_empty["total"]) if balances_after_empty else None,
                failed_count=len(daily_not_processed),
                duplicated_count=len(review_items),
                invalid_count=invalid_link_count,
                status_note=(
                    "⏸️ Daily allowance reached. The remaining links were not processed."
                    if daily_not_processed
                    else "ℹ️ No new eligible links were found. Repeated and previously used links were excluded."
                ),
            )
            if status_message is not None:
                try:
                    await status_message.delete()
                except Exception:
                    logger.debug("[BATCH] Could not remove completed empty-batch status", exc_info=True)
            return

        process_total = len(

            process_links

        )

        if typing_status_done is not None:
            typing_status_done.set()
        if typing_status_task is not None and not typing_status_task.done():
            try:
                await typing_status_task
            except asyncio.CancelledError:
                pass

        status = status_message or await message.bot.send_message(
            chat_id=message.chat.id,
            text=f"<b>Noyra is typing...</b>\n\n<code>{'░' * 10} 0/{process_total} · 0%</code>",
            parse_mode=ParseMode.HTML,
        )



        state = {
            "completed": 0,
            "stage": "Checking X posts",
        }



        done = asyncio.Event()



        progress_task = asyncio.create_task(

            _progress_loop(

                status,

                process_total,

                state,

                done,

            )

        )



        try:

            state["stage"] = "Checking X posts"
            resolved_results = (

                await _resolve_links_with_retries(

                    links=process_links,

                    role=role,

                )

            )

            if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true" or maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                state["paused"] = True
                return "paused"

            valid: list[

                tuple[

                    int,

                    ResolvedTweet,

                ]

            ] = []



            permanent_failures: dict[

                int,

                str,

            ] = {}



            backend_not_processed: dict[

                int,

                str,

            ] = {}



            for index, item in enumerate(

                resolved_results

            ):

                if isinstance(

                    item,

                    ResolvedTweet,

                ):

                    valid.append(

                        (

                            index,

                            item,

                        )

                    )

                    continue



                error = str(

                    item

                    or "Tweet could not be resolved."

                )



                if _is_permission_failure(

                    error

                ):

                    backend_not_processed[

                        index

                    ] = error



                elif _is_permanent_link_failure(

                    error

                ):

                    permanent_failures[

                        index

                    ] = error



                else:

                    backend_not_processed[

                        index

                    ] = error



            # Links that cannot proceed past resolution are already finished

            # jobs. Generation progress starts after these are accounted for.

            state[

                "completed"

            ] = (

                len(

                    permanent_failures

                )

                + len(

                    backend_not_processed

                )

            )



            generated_by_index: dict[

                int,

                GeneratedReply,

            ] = {}



            generation_not_processed: dict[

                int,

                str,

            ] = {}



            async def on_generation_done(

                _index: int,

                _reply: GeneratedReply | None,

                _error: Exception | None,

            ) -> None:

                state[

                    "completed"

                ] = min(

                    process_total,

                    int(

                        state.get(

                            "completed",

                            0,

                        )

                    )

                    + 1,

                )



            state["stage"] = "Generating replies"
            if valid:
                recovered_by_tweet = recovered_replies if resume_after_restart else {}
                pending_generation = []
                for original_index, resolved in valid:
                    recovered = recovered_by_tweet.get(str(resolved.tweet_id))
                    if recovered and recovered.get("text"):
                        generated_by_index[original_index] = GeneratedReply(
                            text=str(recovered["text"]),
                            request_id=str(recovered["request_id"]),
                            provider=str(recovered.get("provider") or "recovered"),
                            model="recovered",
                            angle=str(recovered.get("angle") or ""),
                        )
                    else:
                        pending_generation.append((original_index, resolved))

                if pending_generation:
                    async with _typing_action(message.bot, message.chat.id):
                        (
                            newly_generated,
                            generation_not_processed,
                        ) = await _generate_batch_with_retries(
                            telegram_id=telegram_id,
                            valid=pending_generation,
                            role=role,
                            on_done=on_generation_done,
                        )
                    generated_by_index.update(newly_generated)

            if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true" or maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                state["paused"] = True
                return "paused"



            valid_by_index = {

                index: resolved

                for index, resolved in valid

            }



            completed = [

                (

                    index,

                    valid_by_index[

                        index

                    ],

                    generated,

                )

                for index, generated

                in generated_by_index.items()

                if index in valid_by_index

            ]



            completed.sort(key=lambda item: item[0])
            state["stage"] = "Delivering replies"
            blocks = [

                _result_block(

                    resolved,

                    generated_reply,

                    number=display_number,

                )

                for display_number, (

                    _,

                    resolved,

                    generated_reply,

                ) in enumerate(

                    completed,

                    start=1,

                )

            ]



            failed_links = [

                process_links[

                    index

                ]

                for index in sorted(

                    permanent_failures

                )

                if (

                    0

                    <= index

                    < len(

                        process_links

                    )

                )

            ]



            # Reserve Not Processed for X links that could not be resolved.
            # A fetched tweet whose reply generation exhausted retries gets its
            # own retry-required report instead of being mislabeled as unfetched.
            not_processed_indexes = sorted(backend_not_processed.keys())
            runtime_not_processed = [
                process_links[index]
                for index in not_processed_indexes
                if 0 <= index < len(process_links)
            ]
            generation_retry_links = [
                process_links[index]
                for index in sorted(generation_not_processed)
                if 0 <= index < len(process_links)
            ]
            combined_not_processed = list(dict.fromkeys(runtime_not_processed))

            state[

                "completed"

            ] = process_total



            success_count = len(

                completed

            )



            failed_count = len(

                failed_links

            )



            not_processed_count = len(combined_not_processed)
            generation_retry_count = len(generation_retry_links)
            deferred_count = len(daily_not_processed)



            before_total = int((batch_balances_before or {}).get("total", credit_balance or 0)) if payment_mode else 0
            failed_total = failed_count + not_processed_count + invalid_link_count

            if (await repository.get_bot_setting("provider_generation_paused", "false")).lower() == "true" or maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
                state["paused"] = True
                return "paused"

            if raid_reader_mode:
                # Reserve images globally so parallel reader accounts never reuse a photo.
                for display_number, (_, resolved, generated_reply) in enumerate(completed, start=1):
                    block = _result_block(resolved, generated_reply, number=display_number)
                    image_row = None
                    try:
                        image_row = await reserve_poi_image()
                    except Exception:
                        logger.exception("Could not reserve a POI image; delivering reply without one")
                    if image_row:
                        text_sent = False
                        photo_sent = False
                        try:
                            photo = BufferedInputFile(
                                bytes(image_row["image_bytes"]),
                                filename=f"poi-{int(image_row['id'])}.jpg",
                            )
                            if len(block) <= 1024:
                                await message.bot.send_photo(
                                    chat_id=message.chat.id, photo=photo,
                                    caption=block, parse_mode=ParseMode.HTML,
                                )
                                photo_sent = True
                            else:
                                await message.bot.send_message(
                                    chat_id=message.chat.id, text=block,
                                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                )
                                text_sent = True
                                await message.bot.send_photo(
                                    chat_id=message.chat.id, photo=photo,
                                    caption=f"POI image for reply #{display_number}",
                                )
                                photo_sent = True
                            try:
                                await mark_poi_image_used(int(image_row["id"]))
                            except Exception:
                                logger.exception("Photo was delivered but its POI usage marker could not be saved")
                            continue
                        except Exception:
                            logger.exception("POI image delivery failed; preserving reply delivery")
                            if not photo_sent:
                                try:
                                    await release_poi_image(int(image_row["id"]))
                                except Exception:
                                    logger.exception("Could not release failed POI image reservation")
                            if text_sent:
                                continue
                    await message.bot.send_message(
                        chat_id=message.chat.id, text=block,
                        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                    )
            else:
                chunks = _split_result_blocks(blocks)
                already_sent = (
                    int(durable_batch_entry.get("delivered_chunk_count") or 0)
                    if resume_after_restart and durable_batch_entry else 0
                )
                for chunk_index, chunk in enumerate(chunks):
                    if chunk_index < already_sent:
                        continue
                    await message.bot.send_message(
                        chat_id=message.chat.id, text=chunk,
                        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                    )
                    if durable_batch_key and durable_batch_entry is not None:
                        durable_batch_entry["delivered_chunk_count"] = chunk_index + 1
                        await _save_durable_link_batch(durable_batch_key, durable_batch_entry)

            # Only debit after Telegram confirms the reply chunks were sent.
            if payment_mode:
                for _index, _resolved, generated_reply in completed:
                    charged = await repository.debit_credits(
                        telegram_id,
                        credit_cost,
                        reference=f"reply:{generated_reply.request_id}",
                    )
                    if not charged:
                        logger.error("[CREDITS] Batch reply delivered but debit failed user=%s request=%s", telegram_id, generated_reply.request_id)

            balances_after = await repository.get_credit_balances(telegram_id) if payment_mode else None
            after_total = int((balances_after or {}).get("total", before_total)) if payment_mode else None



            await _send_retry_links(
                message=message,
                failed_links=failed_links,
                not_processed_links=combined_not_processed,
                generation_retry_links=generation_retry_links,
                deferred_links=daily_not_processed,
            )

            await _send_link_review_items(
                bot=message.bot,
                chat_id=message.chat.id,
                telegram_id=telegram_id,
                items=review_items,
            )

            await _send_link_batch_summary(
                telegram_id=telegram_id,
                bot=message.bot,
                chat_id=message.chat.id,
                role=role,
                total_links=submitted_total,
                done_count=success_count,
                credits_before=before_total if payment_mode else None,
                credits_after=after_total,
                failed_count=(
                    failed_count
                    + not_processed_count
                    + generation_retry_count
                    + deferred_count
                ),
                duplicated_count=len(review_items),
                invalid_count=invalid_link_count,
            )

            state["finished"] = True
            done.set()
            await progress_task

        finally:
            if not done.is_set():
                state["stage"] = "Processing stopped"
                done.set()
            if not progress_task.done():
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass





async def _delete_raid_reader_source_message_after_delay(
    *, bot, chat_id: int, message_id: int, delay_seconds: int = 600,
) -> None:
    """Delete only the incoming tagged Raid Reader link after generation finishes."""
    await asyncio.sleep(delay_seconds)
    try:
        await bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
        logger.info(
            "[RAID READER] Deleted source link message chat=%s message=%s after %ss",
            chat_id, message_id, delay_seconds,
        )
    except Exception:
        logger.warning(
            "[RAID READER] Could not delete source link message chat=%s message=%s",
            chat_id, message_id, exc_info=True,
        )


def _schedule_raid_reader_source_message_deletion(message: Message) -> None:
    task = asyncio.create_task(
        _delete_raid_reader_source_message_after_delay(
            bot=message.bot,
            chat_id=int(message.chat.id),
            message_id=int(message.message_id),
            delay_seconds=600,
        ),
        name=f"noyra-raid-reader-delete-{message.message_id}",
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.message(F.text | F.caption | F.photo | F.video | F.document)

async def generate_from_text(

    message: Message,

):

    telegram_id = int(message.from_user.id)
    reader_text = (message.text or message.caption or "").strip()
    is_reader_event = reader_text.startswith(RAID_READER_MESSAGE_PREFIX)

    # X linking is the only onboarding step before a normal user can access Noyra.
    if not is_reader_event and message.chat.type == ChatType.PRIVATE:
        current_role = await role_for(telegram_id)
        if current_role in {"user", "admin"} and not await x_identity.get_linked_account(telegram_id):
            pending_x = await x_identity.get_pending_input_state(telegram_id)
            if pending_x and pending_x.get("awaiting_username"):
                raw_username = (message.text or "").strip()
                prompt_chat_id = pending_x.get("prompt_chat_id")
                prompt_message_id = pending_x.get("prompt_message_id")
                try:
                    if raw_username.lower() == "/cancel":
                        await x_identity.clear_pending_username(telegram_id)
                        if prompt_chat_id and prompt_message_id:
                            await message.bot.edit_message_text(
                                chat_id=int(prompt_chat_id),
                                message_id=int(prompt_message_id),
                                text=_X_LINK_SETUP_TEXT,
                                parse_mode=ParseMode.HTML,
                            )
                            await x_identity.save_setup_prompt(
                                telegram_id, int(prompt_chat_id), int(prompt_message_id)
                            )
                        await message.delete()
                        return
                    clean_username = x_identity.normalize_username(raw_username)
                    await x_identity.set_pending_username(telegram_id, clean_username)
                except ValueError as exc:
                    await x_identity.clear_pending_username(telegram_id)
                    try:
                        await message.delete()
                    except Exception:
                        logger.debug("[X_IDENTITY] Could not delete invalid username message", exc_info=True)
                    if prompt_chat_id and prompt_message_id:
                        await message.bot.edit_message_text(
                            chat_id=int(prompt_chat_id),
                            message_id=int(prompt_message_id),
                            text=(
                                f"{html.escape(str(exc))}\n\n"
                                + _X_LINK_SETUP_TEXT
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                        await x_identity.save_setup_prompt(
                            telegram_id, int(prompt_chat_id), int(prompt_message_id)
                        )
                    else:
                        await _show_x_link_setup(message)
                    return

                confirmation_text = (
                    "<b>Link this X account?</b>\n\n"
                    f"@{html.escape(clean_username)}"
                )
                confirmation_ready = False
                if prompt_chat_id and prompt_message_id:
                    try:
                        await message.bot.edit_message_text(
                            chat_id=int(prompt_chat_id),
                            message_id=int(prompt_message_id),
                            text=confirmation_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=_x_link_confirm_keyboard(),
                        )
                        confirmation_ready = True
                    except Exception:
                        logger.exception(
                            "[X_IDENTITY] Could not edit setup prompt into confirmation for Telegram ID %s; sending fallback",
                            telegram_id,
                        )

                # Never delete the user's username until a confirmation prompt
                # with working Yes/Edit buttons is safely visible.
                if not confirmation_ready:
                    try:
                        fallback = await message.answer(
                            confirmation_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=_x_link_confirm_keyboard(),
                        )
                        await x_identity.save_setup_prompt(
                            telegram_id, int(fallback.chat.id), int(fallback.message_id)
                        )
                        confirmation_ready = True
                    except Exception:
                        logger.exception(
                            "[X_IDENTITY] Could not send fallback confirmation for Telegram ID %s",
                            telegram_id,
                        )

                if confirmation_ready:
                    try:
                        await message.delete()
                    except Exception:
                        logger.debug(
                            "[X_IDENTITY] Could not delete submitted X username message",
                            exc_info=True,
                        )
                return
            if pending_x and pending_x.get("x_username"):
                try:
                    await message.delete()
                except Exception:
                    logger.debug("[X_IDENTITY] Could not delete message sent while awaiting confirmation", exc_info=True)
                prompt_chat_id = pending_x.get("prompt_chat_id")
                prompt_message_id = pending_x.get("prompt_message_id")
                if prompt_chat_id and prompt_message_id:
                    await message.bot.edit_message_text(
                        chat_id=int(prompt_chat_id),
                        message_id=int(prompt_message_id),
                        text=(
                            "<b>Link this X account?</b>\n\n"
                            f"@{html.escape(str(pending_x['x_username']))}"
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_x_link_confirm_keyboard(),
                    )
                return
            if pending_x:
                try:
                    await message.delete()
                except Exception:
                    logger.debug("[X_IDENTITY] Could not delete message sent before Send was tapped", exc_info=True)
                return
            await _show_x_link_setup(message)
            return

    if not is_reader_event and telegram_id in _pending_feedback:
        feedback_text = str(message.text or "").strip()
        if feedback_text.lower() in {"/cancel", "/start"}:
            _pending_feedback.discard(telegram_id)
            _pending_feedback_drafts.pop(telegram_id, None)
            await repository.dismiss_feedback_prompt(telegram_id)
            await message.answer(
                await _user_dashboard_text(telegram_id, _display_name_from_user(message.from_user)),
                parse_mode=ParseMode.HTML,
                reply_markup=await _creator_home_keyboard(telegram_id),
                disable_web_page_preview=True,
            )
            return
        if not feedback_text:
            await message.answer("Please send your feedback as a text message, or tap Not now.")
            return
        if len(feedback_text) > 3000:
            await message.answer("Please keep your feedback under 3,000 characters.")
            return
        _pending_feedback.discard(telegram_id)
        _pending_feedback_drafts[telegram_id] = feedback_text
        prompt_message = _pending_feedback_messages.get(telegram_id)
        if prompt_message:
            prompt_chat_id, prompt_message_id = prompt_message
            try:
                await message.bot.edit_message_text(
                    chat_id=prompt_chat_id,
                    message_id=prompt_message_id,
                    text=(
                        "<b>Review your feedback</b>\n\n"
                        f"{html.escape(feedback_text)}\n\n"
                        "Send this feedback to the Noyra AI team?"
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_feedback_review_keyboard(),
                )
            except Exception:
                logger.exception("[FEEDBACK] Could not update feedback prompt for %s", telegram_id)
                await message.answer("I couldn't update the feedback message. Please try again.")
        else:
            await message.answer("I couldn't find the feedback message. Please tap Drop Feedback again.")
        return

    # Admin prompts have priority over every general-purpose text collector.
    # Restore directly from Postgres as a second line of defence if an in-memory
    # snapshot was lost or stale during a deployment/restart.
    if not is_reader_event and (message.text or message.caption or message.photo or message.video or message.document):
        pending_admin_action = await _restore_pending_admin_action(telegram_id)
        if pending_admin_action and await _handle_pending_admin_action(message):
            return

    if not is_reader_event and message.text and await _x_comment_capture_input(message):
        return

    if not is_reader_event and message.text and await _x_repost_capture_input(message):
        return

    if not is_reader_event and message.text and await _x_bookmarks_capture_input(message):
        return

    if not is_reader_event and message.text and await _x_likes_capture_input(message):
        return

    if not is_reader_event and message.text and await _x_views_capture_input(message):
        return

    # Owner assignment/login prompts must run before Raid Reader sender routing.

    # Owner assignment/login prompts must run before Raid Reader sender routing.
    # Otherwise the admin's owner ID can be mistaken for an incoming reader DM.
    if not is_reader_event and message.text and await _handle_reader_management_message(message):
        return

    # Only explicitly tagged messages emitted by the Telethon listener may
    # enter the automatic Raid Reader pipeline. Sender identity alone is not
    # sufficient: the same Telegram account can also submit manual links and
    # must receive the normal Confirm / Cancel review flow.
    if is_reader_event:
        # Schedule cleanup immediately, before owner lookup or any other early-return path.
        _schedule_raid_reader_source_message_deletion(message)
        reader_payload = reader_text[len(RAID_READER_MESSAGE_PREFIX):].strip()
        try:
            reader_owner_id = await repository.get_raid_reader_owner(telegram_id)
        except Exception:
            logger.exception(
                "[RAID READER] Owner lookup failed for tagged event from reader=%s",
                telegram_id,
            )
            reader_owner_id = None

        if reader_owner_id is None:
            logger.warning(
                "[RAID READER] Ignored tagged event from unassigned reader=%s",
                telegram_id,
            )
            return

        owner_id = int(reader_owner_id)
        owner_role = await role_for(owner_id)
        reader_links = extract_tweet_links(reader_payload, include_duplicates=True)
        if not reader_links:
            logger.info(
                "[RAID READER] Tagged event contained no X links; reader=%s owner=%s",
                telegram_id, owner_id,
            )
            return
        if owner_role not in {"user", "admin", "super_admin"}:
            await message.bot.send_message(
                chat_id=owner_id,
                text="Raid Reader could not generate replies because the owner account is unavailable.",
            )
            return
        if maintenance_blocks_generation(owner_role, await repository.is_maintenance_mode()):
            await message.bot.send_message(
                chat_id=owner_id,
                text=MAINTENANCE_USER_NOTICE,
                reply_markup=_maintenance_navigation_keyboard(),
            )
            return
        balances_before = (
            await repository.get_credit_balances(owner_id)
            if owner_role in {"user", "admin"} else None
        )
        logger.info(
            "[RAID READER] Auto-generating %s link(s) for owner=%s from reader=%s",
            len(reader_links), owner_id, telegram_id,
        )
        await _handle_link_batch(
            message=message,
            role=owner_role,
            telegram_id=owner_id,
            links=reader_links,
            batch_balances_before=balances_before,
            raid_reader_mode=True,
        )
        return

    if telegram_id in _pending_referral_campaign_time:
        raw_time = (message.text or "").strip()
        if raw_time.lower() == "/cancel":
            _pending_referral_campaign_time.discard(telegram_id)
            await message.answer("Daily delivery time left unchanged.")
            return
        try:
            await referral_campaigns.set_daily_time(raw_time)
        except ValueError:
            await message.answer("Use a valid 24-hour time in HH:MM format, such as 12:00 UTC, or send /cancel.")
            return
        _pending_referral_campaign_time.discard(telegram_id)
        await message.answer(f"Daily referral delivery time saved: {raw_time} UTC.")
        return

    if telegram_id in _pending_referral_campaign_milestone:
        raw_bonus = (message.text or "").strip()
        if raw_bonus.lower() == "/cancel":
            _pending_referral_campaign_milestone.discard(telegram_id)
            await message.answer("Milestone bonus left unchanged.")
            return
        parts = [part.strip() for part in raw_bonus.split("|", 1)]
        if len(parts) != 2 or not parts[0].isdigit():
            await message.answer("Use this format: 10 | 500 credits. Or send /cancel.")
            return
        try:
            await referral_campaigns.set_milestone_bonus(int(parts[0]), parts[1])
        except ValueError as exc:
            await message.answer(str(exc) + " Or send /cancel.")
            return
        _pending_referral_campaign_milestone.discard(telegram_id)
        await message.answer("Referral milestone bonus saved.")
        return

    if message.from_user.id in _pending_support_open:
        pending = _pending_support_open.get(message.from_user.id, {})
        supplied = (message.text or "").strip()
        if supplied.lower() == "/cancel":
            _pending_support_open.pop(message.from_user.id, None)
            await message.bot.edit_message_text(
                "<b>Noyra Support Inbox</b>\n\nOpen Ticket cancelled. Use /support to reopen the inbox.",
                chat_id=int(pending.get("chat_id", message.chat.id)),
                message_id=int(pending.get("message_id", 0)),
                parse_mode=ParseMode.HTML,
            )
            await message.answer("Ticket lookup cancelled.")
            return
        code = supplied.upper()
        ticket = await repository.get_support_ticket(code)
        if not ticket or ticket.get("status") == "closed":
            await message.answer("That active ticket ID was not found. Send a valid ID or /cancel.")
            return
        _pending_support_open.pop(message.from_user.id, None)
        await message.bot.edit_message_text(
            _support_ticket_text(ticket),
            chat_id=int(pending["chat_id"]),
            message_id=int(pending["message_id"]),
            parse_mode=ParseMode.HTML,
            reply_markup=_support_ticket_markup(ticket),
        )
        await message.answer(f"Opened {code}.")
        return

    if message.from_user.id in _pending_support_closes:
        pending = _pending_support_closes.get(message.from_user.id, {})
        reason = (message.text or message.caption or "").strip()
        code = str(pending.get("ticket_code") or "")
        if reason.lower() == "/cancel":
            _pending_support_closes.pop(message.from_user.id, None)
            ticket = await repository.get_support_ticket(code)
            if ticket:
                await message.bot.edit_message_text(
                    _support_ticket_text(ticket),
                    chat_id=int(pending["chat_id"]),
                    message_id=int(pending["message_id"]),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_support_ticket_markup(ticket),
                )
            await message.answer("Ticket closure cancelled.")
            return
        if not reason or reason.startswith("/"):
            await message.answer("Please send a clear closure reason, or /cancel.")
            return
        if len(reason) > 1500:
            await message.answer("Keep the closure reason under 1,500 characters.")
            return
        ticket = await repository.get_support_ticket(code)
        if not ticket or ticket.get("status") == "closed":
            _pending_support_closes.pop(message.from_user.id, None)
            await message.answer("This ticket is no longer active.")
            return
        notice = (
            f"Noyra Support — {code}\n\n"
            "Your support ticket has been closed.\n\n"
            f"Reason: {reason}\n\n"
            "Thank you for using Noyra AI. If you need help again, contact Support anytime."
        )
        try:
            await message.bot.send_message(int(ticket["telegram_id"]), notice)
            closed = await repository.close_support_ticket(code, close_reason=reason)
            if not closed:
                raise RuntimeError("Ticket status changed before closure.")
        except Exception:
            logger.warning("[SUPPORT] Could not notify user and close ticket %s", code, exc_info=True)
            await message.answer("The user could not be notified, so the ticket remains active. Please retry.")
            return
        _pending_support_closes.pop(message.from_user.id, None)
        await message.answer(f"Closure notice sent and {code} closed.")
        await _render_support_inbox(message, page=0, edit=False)
        return

    if message.from_user.id in _pending_support_replies:
        code = _pending_support_replies.get(message.from_user.id, "")
        response_text = (message.text or message.caption or "").strip()
        if response_text.lower() == "/cancel":
            _pending_support_replies.pop(message.from_user.id, None)
            await message.answer("Support reply cancelled.")
            return
        if not response_text or response_text.startswith("/"):
            await message.answer("Please send the reply text, or /cancel.")
            return
        if len(response_text) > 3500:
            await message.answer("Keep the support reply under 3,500 characters.")
            return
        ticket = await repository.get_support_ticket(code)
        if not ticket or ticket.get("status") == "closed":
            _pending_support_replies.pop(message.from_user.id, None)
            await message.answer("This ticket is no longer active.")
            return
        try:
            await message.bot.send_message(
                int(ticket["telegram_id"]),
                f"💬 Noyra Support — {code}\n\n{response_text}",
            )
            await repository.add_support_ticket_reply(code, int(message.from_user.id), response_text)
        except Exception:
            logger.warning("[SUPPORT] Could not deliver reply for %s", code, exc_info=True)
            await message.answer("The reply could not be delivered. The ticket remains active.")
            return
        _pending_support_replies.pop(message.from_user.id, None)
        await message.answer(f"Your reply was delivered to the user for {code}.")
        return

    if message.from_user.id in _pending_support_tickets:
        support_text = (message.text or message.caption or "").strip()
        if support_text.lower() == "/cancel":
            _pending_support_tickets.discard(message.from_user.id)
            await message.answer("Support request cancelled.")
            return
        if not support_text or support_text.startswith("/"):
            await message.answer("Please describe the issue in a message, or send /cancel.")
            return
        if len(support_text) > 2500:
            await message.answer("Please keep your support description under 2,500 characters.")
            return
        role = await role_for(message.from_user.id)
        if role not in {"user", "admin", "super_admin"}:
            _pending_support_tickets.discard(message.from_user.id)
            await message.answer("Your account cannot submit a support request.")
            return
        ticket = await repository.create_support_ticket(
            int(message.from_user.id),
            display_name=_display_name_from_user(message.from_user),
            username=getattr(message.from_user, "username", None),
            issue=support_text,
        )
        _pending_support_tickets.discard(message.from_user.id)
        admin_ids = sorted(get_settings().super_admin_ids)
        username = f"@{message.from_user.username}" if message.from_user.username else "not set"
        notice = (
            f"🆘 NOYRA SUPPORT TICKET\n"
            f"Ticket: {ticket['ticket_code']}\n"
            f"Name: {_display_name_from_user(message.from_user)}\n"
            f"Username: {username}\n"
            f"Telegram ID: {message.from_user.id}\n\n"
            f"{support_text}\n\n"
            f"Open /support to manage this ticket."
        )
        delivered_to_admin = False
        for admin_id in admin_ids:
            try:
                await message.bot.send_message(admin_id, notice)
                delivered_to_admin = True
                break
            except Exception:
                logger.warning("[SUPPORT] Could not notify Super Admin %s for %s", admin_id, ticket["ticket_code"], exc_info=True)
        if delivered_to_admin:
            await message.answer(
                f"Your support request has been submitted.\n\n"
                f"<b>Ticket ID:</b> <code>{ticket['ticket_code']}</code>\n"
                "Our team will reply to you here. Keep this ticket ID for reference.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await message.answer(
                f"Your request was saved as {ticket['ticket_code']}, but the support team "
                "could not be notified right now. Please try again later."
            )
        return

    if message.text and message.from_user.id in _pending_user_gifts:
        if await _handle_user_gift_input(message):
            return

    if message.text and await _handle_payment_method_add_input(message):
        return


    if message.text and message.from_user.id in _pending_gas_purchase_inputs:
        telegram_id = int(message.from_user.id)
        pending = _pending_gas_purchase_inputs.get(telegram_id, {})
        chat_id = int(pending.get("chat_id", message.chat.id))
        message_id = int(pending.get("message_id", 0))
        raw = message.text.strip()
        if raw.lower() == "/cancel":
            _pending_gas_purchase_inputs.pop(telegram_id, None)
            await _gas_bot_edit_message_text(message.bot,
                "<b>Gas purchase cancelled.</b>", chat_id=chat_id, message_id=message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                ]]),
            )
            try:
                await message.delete()
            except Exception:
                pass
            return
        if pending.get("step") == "amount":
            try:
                usd_amount = normalize_usd(raw)
                if usd_amount > Decimal("100000000"):
                    raise GasError("The maximum native Gas purchase is $100,000,000.")
            except (GasError, InvalidOperation, ValueError):
                await _gas_bot_edit_message_text(message.bot,
                    "<b>Invalid purchase amount.</b>\n\nEnter a positive USD amount up to $100,000,000.",
                    chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Cancel", callback_data="gas:buy_cancel")
                    ]]),
                )
                return
            try:
                await message.delete()
            except Exception:
                pass
            pending["usd_amount"] = format(usd_amount, "f")
            pending["step"] = "asset"
            await _gas_bot_edit_message_text(
                message.bot,
                "<b>Choose Native Asset</b>\n\n"
                f"<b>USD value:</b> <code>${usd_amount:,.2f}</code>\n"
                "Choose the Gas token you want to buy.",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                reply_markup=_native_asset_picker_keyboard(),
            )
            return
        if pending.get("step") == "network_search":
            matches = _find_native_asset_matches(raw)
            try:
                await message.delete()
            except Exception:
                pass
            if not matches:
                await _gas_bot_edit_message_text(
                    message.bot,
                    "<b>Network not available yet.</b>\n\nTry ETH, BNB, SOL or TON. Other networks appear once configured and enabled.",
                    chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Search Again", callback_data="gas:asset_search"),
                        InlineKeyboardButton(style="success",  text="← Back", callback_data="gas:asset_picker"),
                    ]]),
                )
                pending["step"] = "asset"
                return
            pending["step"] = "asset"
            await _gas_bot_edit_message_text(
                message.bot, "<b>Select Network</b>\n\nChoose the matching native asset to continue.",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                reply_markup=_native_asset_search_keyboard(matches),
            )
            return
        if pending.get("step") == "address":
            asset = str(pending.get("asset") or "")
            try:
                destination = native_gas_adapter.validate_native_destination(asset, raw)
                usd_amount = normalize_usd(pending.get("usd_amount", "0"))
            except (GasNetworkError, GasError, InvalidOperation, ValueError) as exc:
                try:
                    await message.delete()
                except Exception:
                    pass
                await _gas_bot_edit_message_text(message.bot,
                    f"<b>Invalid destination address.</b>\n\n{html.escape(str(exc))}\nSend a valid address or /cancel.",
                    chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="Cancel", callback_data="gas:buy_cancel")
                    ]]),
                )
                return
            try:
                await message.delete()
            except Exception:
                pass
            try:
                market_price = await gas_price_service.get_market_price_usd(asset)
                base_quote = calculate_gas_quote(asset, usd_amount, market_price)
                estimate = await native_gas_adapter.estimate_transfer(
                    asset, destination, base_quote.native_amount, market_price,
                    chain_id=int(pending["chain_id"]) if pending.get("chain_id") is not None else None,
                )
                quote = calculate_gas_quote(
                    asset, usd_amount, market_price,
                    network_fee_usd=estimate.network_fee_usd,
                    network_fee_native=estimate.network_fee_native,
                    network=estimate.network,
                )
                saved = await gas_service.persist_purchase_quote(
                    telegram_id, quote, destination,
                    chain_id=estimate.chain_id,
                    gas_limit=estimate.gas_limit,
                    max_fee_per_gas=estimate.max_fee_per_gas,
                    wallet_address=estimate.wallet_address,
                    explorer_url=estimate.explorer_url,
                )
            except (GasPricingError, GasNetworkError, GasError) as exc:
                await _gas_bot_edit_message_text(message.bot,
                    f"<b>Couldn't prepare a Gas quote.</b>\n\n{html.escape(str(exc))}\n\n"
                    "No USD Gas was reserved. Please try again.",
                    chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                    ]]),
                )
                _pending_gas_purchase_inputs.pop(telegram_id, None)
                return
            except Exception:
                logger.exception("[GAS] Could not create purchase quote for Telegram ID %s", telegram_id)
                await _gas_bot_edit_message_text(message.bot,
                    "<b>Couldn't prepare a Gas quote.</b>\n\nNo USD Gas was reserved. Please try again.",
                    chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(style="success",  text="My Gas", callback_data="gas:open")
                    ]]),
                )
                _pending_gas_purchase_inputs.pop(telegram_id, None)
                return
            _pending_gas_purchase_inputs.pop(telegram_id, None)
            network_label = (
                "Testnet"
                if any(term in str(quote.network).lower() for term in ("testnet", "sepolia", "devnet"))
                else "Mainnet"
            )
            await _gas_bot_edit_message_text(message.bot,
                f"<b>Confirm {html.escape(asset)} Gas</b>\n\n"
                f"<b>Asset:</b> <code>{html.escape(asset)} · {network_label}</code>\n\n"
                f"<b>To:</b> <code>{html.escape(destination)}</code>\n\n"
                f"<b>Receive:</b> <code>{format_native_amount(quote.native_amount)} {html.escape(asset)}</code>\n\n"
                f"<b>Fees:</b> <code>${quote.service_fee_usd:,.2f} + {format_native_amount(quote.network_fee_native)} {html.escape(asset)}</code>\n\n"
                f"<b>Total:</b> <code>${quote.total_debit_usd:,.2f}</code>\n\n"
                "<i>Expires in 60s. No debit until confirmed.</i>",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="Confirm Purchase", callback_data=f"gas:quote_confirm:{saved['id']}"),
                    InlineKeyboardButton(style="success",  text="Cancel", callback_data=f"gas:quote_cancel:{saved['id']}"),
                ]]),
                disable_web_page_preview=True,
            )
            await gas_service.attach_quote_message(
                telegram_id, str(saved["id"]), chat_id, message_id
            )
            asyncio.create_task(_refresh_native_gas_quote_session(
                message.bot, telegram_id, str(saved["id"]), chat_id, message_id,
                str(saved["session_id"]), saved["session_expires_at"],
            ))
            return

    if message.text and message.from_user.id in _pending_gas_deposits:
        telegram_id = int(message.from_user.id)
        raw = message.text.strip()
        pending_message = _pending_gas_deposit_messages.get(telegram_id, {})
        chat_id = int(pending_message.get("chat_id", message.chat.id))
        message_id = int(pending_message.get("message_id", 0))
        if raw.lower() == "/cancel":
            _pending_gas_deposits.discard(telegram_id)
            _pending_gas_deposit_messages.pop(telegram_id, None)
            await _gas_bot_edit_message_text(message.bot,
                "<b>Gas deposit cancelled.</b>",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
            )
            return
        try:
            naira_amount = Decimal(raw.replace(",", "").replace("₦", "").strip())
            if not naira_amount.is_finite() or naira_amount <= 0 or naira_amount > Decimal("160000000000"):
                raise GasError("Enter a valid amount up to ₦160,000,000,000.")
            current_gas_rate = await gas_naira_per_usd()
            usd_amount = naira_to_usd(naira_amount, rate=current_gas_rate)
        except (GasError, InvalidOperation, ValueError):
            await _gas_bot_edit_message_text(message.bot,
                "<b>Invalid Gas deposit amount.</b>\n\nEnter a positive amount in ₦ up to ₦160,000,000,000.",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="Cancel", callback_data="gas:cancel_input")
                ]]),
            )
            return
        try:
            await message.delete()
        except Exception:
            logger.debug("Could not delete Gas deposit amount message for Telegram ID %s", telegram_id)
        _pending_gas_deposits.discard(telegram_id)
        _pending_gas_deposit_messages.pop(telegram_id, None)
        naira_credit_usd = usd_amount
        await _gas_bot_edit_message_text(message.bot,
            "<b>Choose Gas Deposit Method</b>\n\n"
            f"USD value: <code>${usd_amount:,.2f}</code>\n"
            f"Naira payment: <code>₦{int(naira_amount):,}</code> · Gas credit: <code>${naira_credit_usd:,.2f}</code>\n\n"
            "Choose how you want to pay.",
            chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(style="success",  text="Naira", callback_data=f"gas:naira:{format(usd_amount, 'f')}"),
                InlineKeyboardButton(style="success",  text="Crypto", callback_data=f"gas:crypto:{format(usd_amount, 'f')}"),
            ]]),
        )
        return

    if message.text and message.from_user.id in _pending_credit_purchases:
        raw = message.text.strip()
        pending_message = _pending_credit_purchase_messages.get(message.from_user.id, {})
        chat_id = int(pending_message.get("chat_id", message.chat.id))
        message_id = int(pending_message.get("message_id", 0))
        if raw.lower() == "/cancel":
            _pending_credit_purchases.discard(message.from_user.id)
            _pending_credit_purchase_messages.pop(message.from_user.id, None)
            await message.bot.edit_message_text(
                "<b>Credit purchase cancelled.</b>",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
            )
            return
        if not raw.isdigit() or not 1 <= int(raw) <= 100_000_000:
            await message.bot.edit_message_text(
                "<b>Invalid credit amount.</b>\n\nEnter a whole number from 1 to 100,000,000.",
                chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:purchase_cancel")
                ]]),
            )
            return
        if await role_for(message.from_user.id) not in {"user", "admin"}:
            _pending_credit_purchases.discard(message.from_user.id)
            _pending_credit_purchase_messages.pop(message.from_user.id, None)
            await message.answer("Purchases are available to user and admin accounts.")
            return
        credits = int(raw)
        # Remove the user's typed amount after it has been accepted; keep the
        # bot's prompt message and reuse it for the payment-method selector.
        try:
            await message.delete()
        except Exception:
            logger.debug(
                "[PAYMENT CHECKOUT] Could not delete custom credit amount message for Telegram ID %s",
                message.from_user.id,
                exc_info=True,
            )
        await message.bot.edit_message_text(
            f"<code>Choose payment method</code>\n\n"
            f"<code>Purchase: 💳 {credits:,} credits</code>"
            + _credit_purchase_promo_text(credits, await _credit_purchase_bonus_amount(credits)),
            chat_id=chat_id,
            message_id=message_id,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(style="success",  text="Naira Pay", callback_data=f"credits:naira:{credits}"),
                    InlineKeyboardButton(style="success",  text="Crypto Pay", callback_data=f"credits:crypto:{credits}"),
                ],
                [InlineKeyboardButton(style="success",  text="Cancel", callback_data="credits:open")],
            ]),
        )
        _pending_credit_purchases.discard(message.from_user.id)
        _pending_credit_purchase_messages.pop(message.from_user.id, None)
        return

    if message.text and message.from_user.id in _pending_persona_filters:
        raw_filters = message.text.strip()
        if await role_for(message.from_user.id) not in {"user", "admin", "super_admin"}:
            _pending_persona_filters.discard(message.from_user.id)
            await message.answer("Your account cannot use this option.")
            return
        try:
            parsed_filters = parse_filter_words(raw_filters)
            if not parsed_filters:
                raise ValueError("Add at least one word or phrase.")
            await repository.set_creator_filter_words(message.from_user.id, parsed_filters)
        except ValueError as exc:
            await message.answer(str(exc) + " Try again, or use the buttons above to cancel or clear.")
            return
        _pending_persona_filters.discard(message.from_user.id)
        await message.answer(
            f"Saved {len(parsed_filters)} filter word(s)/phrase(s). Noyra will reject and regenerate replies containing them."
        )
        return

    if message.text and message.from_user.id in _pending_persona_prompts:
        raw_prompt = message.text.strip()
        if raw_prompt.lower() == "/cancel":
            _pending_persona_prompts.discard(message.from_user.id)
            await message.answer("Custom reply prompt left unchanged.")
            return
        if raw_prompt.lower() == "/clear":
            if await role_for(message.from_user.id) not in {"user", "admin", "super_admin"}:
                _pending_persona_prompts.discard(message.from_user.id)
                await message.answer("Your account cannot use this option.")
                return
            await repository.set_creator_custom_prompt(message.from_user.id, "")
            current_role = await role_for(message.from_user.id)
            current_mode = await repository.get_creator_reply_mode(message.from_user.id, current_role)
            if current_mode == "custom":
                await repository.set_creator_reply_mode(message.from_user.id, "basic")
            _pending_persona_prompts.discard(message.from_user.id)
            await message.answer(
                "Your custom reply prompt has been cleared. "
                "Reply mode was switched to Basic so generation can continue."
                if current_mode == "custom"
                else "Your custom reply prompt has been cleared."
            )
            return
        if not raw_prompt or len(raw_prompt) > 1200:
            await message.answer("Your custom prompt must be between 1 and 1,200 characters. Try again or send /cancel.")
            return
        if await role_for(message.from_user.id) not in {"user", "admin", "super_admin"}:
            _pending_persona_prompts.discard(message.from_user.id)
            await message.answer("Your account cannot use this option.")
            return
        await repository.set_creator_custom_prompt(message.from_user.id, raw_prompt)
        _pending_persona_prompts.discard(message.from_user.id)
        await message.answer("Your custom reply prompt has been saved. It will guide future replies.")
        return

    if (message.text or message.caption or message.photo or message.video or message.document) and await _handle_pending_admin_action(message):
        return



    telegram_id = message.from_user.id



    role = await role_for(

        telegram_id

    )



    if role is None:

        await message.answer(

            "Your Noyra account is currently suspended. Please contact support."

        )

        return



    # Every real Noyra interaction refreshes user analytics activity.

    await _remember_user(

        message.from_user

    )



    text = (

        message.text

        or message.caption

        or ""

    ).strip()

    if message.document:
        from .document_extractor import (
            DocumentExtractionError,
            extract_document_text,
        )

        document = message.document
        filename = str(document.file_name or "uploaded-file").strip()
        file_size = int(document.file_size or 0)
        max_file_size = 20 * 1024 * 1024

        if file_size > max_file_size:
            await message.answer(
                "This file is too large. Please upload a file under 20 MB."
            )
            return

        try:
            telegram_file = await message.bot.get_file(document.file_id)
            downloaded = io.BytesIO()
            await message.bot.download_file(
                telegram_file.file_path,
                destination=downloaded,
            )
            extracted_text = extract_document_text(
                filename,
                downloaded.getvalue(),
            )
        except DocumentExtractionError as exc:
            await message.answer(str(exc))
            return
        except Exception:
            logger.exception(
                "[DOCUMENT] Could not download or extract file %s from user %s",
                filename,
                telegram_id,
            )
            await message.answer(
                "I couldn't read that file. Please try uploading it again."
            )
            return

        if downloaded.getbuffer().nbytes > max_file_size:
            await message.answer(
                "This file is too large. Please upload a file under 20 MB."
            )
            return

        text = "\n".join(part for part in (text, extracted_text) if part).strip()

    if not text:

        return



    if text.startswith("/"):

        return



    links = extract_tweet_links(text, include_duplicates=True)



    # Batch mode: one or more X links anywhere in the same Telegram text.

    # They do not need blank lines or separators.

    if links:

        if maintenance_blocks_generation(role, await repository.is_maintenance_mode()):
            await message.answer(MAINTENANCE_USER_NOTICE, reply_markup=_maintenance_navigation_keyboard())
            return

        await _queue_link_batch(

            message=message,

            role=role,

            telegram_id=telegram_id,

            links=links,

        )

        return



    await message.answer("Invalid X link. Please send X tweet links.")
    return



def build_dispatcher() -> Dispatcher:

    dispatcher = Dispatcher()
    # Callback acknowledgement remains lightweight; workflow persistence middleware is disabled.
    dispatcher.callback_query.outer_middleware(CallbackAcknowledgementMiddleware())
    dispatcher.callback_query.outer_middleware(XIdentityGateMiddleware())
    # Feature-vote handlers must precede the general message/callback handlers.
    dispatcher.include_router(feature_vote_router)
    dispatcher.include_router(router)

    return dispatcher