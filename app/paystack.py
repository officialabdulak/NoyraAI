from __future__ import annotations

import hashlib
import html
import hmac
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from typing import Any

import httpx
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .config import get_settings
from .db import pool
from .gas import gas_naira_per_usd, gas_service, naira_to_usd
from .credit_pricing import credit_purchase_ngn_per_credit
from .payments import payment_service
from . import subscriptions, secure_config

logger = logging.getLogger(__name__)
PAYSTACK_API = "https://api.paystack.co"


def _safe_paystack_log_value(value: Any, limit: int = 180) -> str:
    """Keep useful provider diagnostics while stripping common customer secrets."""
    if value is None:
        return ""
    if not isinstance(value, (str, int, float, bool)):
        return ""
    text = str(value)
    text = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[redacted-email]", text)
    text = re.sub(r"(?<!\d)\d{8,}(?!\d)", "[redacted-number]", text)
    text = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[redacted]", text)
    return text[:limit]


def _paystack_failure_diagnostics(payload: Any) -> dict[str, Any]:
    """Extract only allowlisted, sanitized fields from a failed Paystack response."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    return {
        "code": _safe_paystack_log_value(payload.get("code"), 80),
        "type": _safe_paystack_log_value(payload.get("type"), 80),
        "next_step": _safe_paystack_log_value(meta.get("nextStep"), 240),
        "data_message": _safe_paystack_log_value(data.get("message"), 180),
        "gateway_response": _safe_paystack_log_value(data.get("gateway_response"), 180),
        "error_code_mapping_not_found": bool(payload.get("errorCodeMappingNotFound")),
    }


class PaystackError(RuntimeError):
    pass


class PaystackService:
    """In-Telegram temporary bank-transfer checkout with verified, idempotent crediting."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS paystack_transactions (
        id UUID PRIMARY KEY,
        reference TEXT NOT NULL UNIQUE,
        telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
        purpose TEXT NOT NULL CHECK (purpose IN ('credits','subscription','gas','gas_native')),
        gas_quote_id UUID,
        credits BIGINT,
        plan_id TEXT,
        subscription_intent_id UUID,
        amount_ngn NUMERIC(14,2) NOT NULL CHECK (amount_ngn > 0),
        amount_kobo BIGINT NOT NULL CHECK (amount_kobo > 0),
        ngn_per_usd NUMERIC(14,4) NOT NULL CHECK (ngn_per_usd > 0),
        currency TEXT NOT NULL DEFAULT 'NGN' CHECK (currency='NGN'),
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','paid','failed','cancelled')),
        checkout_active BOOLEAN NOT NULL DEFAULT TRUE,
        authorization_url TEXT,
        account_name TEXT,
        account_number TEXT,
        bank_name TEXT,
        account_expires_at TIMESTAMPTZ,
        display_text TEXT,
        checkout_chat_id BIGINT,
        checkout_message_id BIGINT,
        notification_claimed_at TIMESTAMPTZ,
        notification_sent_at TIMESTAMPTZ,
        checkout_delete_claimed_at TIMESTAMPTZ,
        checkout_deleted_at TIMESTAMPTZ,
        paystack_transaction_id BIGINT UNIQUE,
        verified_payload JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        paid_at TIMESTAMPTZ,
        credit_purchase_whitelisted BOOLEAN NOT NULL DEFAULT FALSE,
        CHECK ((purpose='credits' AND credits IS NOT NULL AND credits > 0 AND plan_id IS NULL)
            OR (purpose='subscription' AND credits IS NULL AND plan_id IS NOT NULL)
            OR (purpose IN ('gas','gas_native') AND credits IS NULL AND plan_id IS NULL))
    );
    CREATE INDEX IF NOT EXISTS ix_paystack_transactions_user_created
      ON paystack_transactions(telegram_id,created_at DESC);
    CREATE INDEX IF NOT EXISTS ix_paystack_transactions_status_created
      ON paystack_transactions(status,created_at);
    """

    async def ensure_schema(self) -> None:
        await pool().execute(self.SCHEMA)
        # Safe additive migration for installations that already created the hosted-checkout table.
        await pool().execute("""
            ALTER TABLE paystack_transactions
              ADD COLUMN IF NOT EXISTS account_name TEXT,
              ADD COLUMN IF NOT EXISTS account_number TEXT,
              ADD COLUMN IF NOT EXISTS bank_name TEXT,
              ADD COLUMN IF NOT EXISTS account_expires_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS display_text TEXT,
              ADD COLUMN IF NOT EXISTS checkout_active BOOLEAN NOT NULL DEFAULT TRUE,
              ADD COLUMN IF NOT EXISTS checkout_chat_id BIGINT,
              ADD COLUMN IF NOT EXISTS checkout_message_id BIGINT,
              ADD COLUMN IF NOT EXISTS notification_claimed_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS notification_sent_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS checkout_delete_claimed_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS checkout_deleted_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS admin_notification_claimed_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS admin_notification_sent_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS credit_purchase_whitelisted BOOLEAN NOT NULL DEFAULT FALSE,
              ADD COLUMN IF NOT EXISTS gas_quote_id UUID,
              ADD COLUMN IF NOT EXISTS fulfillment_claimed_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS fulfilled_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS fulfillment_failed_at TIMESTAMPTZ
        """)
        await pool().execute("""
            ALTER TABLE paystack_transactions
              DROP CONSTRAINT IF EXISTS paystack_transactions_purpose_check,
              DROP CONSTRAINT IF EXISTS paystack_transactions_check
        """)
        await pool().execute("""
            ALTER TABLE paystack_transactions
              ADD CONSTRAINT paystack_transactions_purpose_check
                CHECK (purpose IN ('credits','subscription','gas','gas_native')),
              ADD CONSTRAINT paystack_transactions_check
                CHECK (
                  (purpose='credits' AND credits IS NOT NULL AND credits > 0 AND plan_id IS NULL)
                  OR (purpose='subscription' AND credits IS NULL AND plan_id IS NOT NULL)
                  OR (purpose IN ('gas','gas_native') AND credits IS NULL AND plan_id IS NULL)
                )
        """)
        # Preserve the whitelist snapshot for special-rate checkouts created before
        # this column existed. A 1:1 NGN amount is the special purchase price.
        await pool().execute("""
            UPDATE paystack_transactions pt
            SET credit_purchase_whitelisted=TRUE,updated_at=NOW()
            WHERE pt.purpose='credits' AND pt.status='pending'
              AND pt.amount_ngn=pt.credits
              AND EXISTS (
                  SELECT 1 FROM credit_purchase_whitelist w
                  WHERE w.telegram_id=pt.telegram_id
              )
              AND pt.credit_purchase_whitelisted=FALSE
        """)

    def _settings(self):
        return get_settings()

    def _secret(self) -> str:
        return str(self._settings().PAYSTACK_SECRET_KEY or "").strip()

    def _webhook_secret(self) -> str:
        return str(self._settings().PAYSTACK_WEBHOOK_SECRET or "").strip() or self._secret()

    def _rate(self) -> Decimal:
        raw = str(self._settings().PAYSTACK_NGN_PER_USD or "").strip()
        try:
            rate = Decimal(raw)
        except Exception as exc:
            raise PaystackError("The NGN-per-USD rate has not been migrated from the previous Naira settings.") from exc
        if not rate.is_finite() or rate <= 0 or rate > Decimal("10000000"):
            raise PaystackError("The saved NGN-per-USD rate is invalid.")
        return rate

    async def _current_rate(self) -> Decimal:
        """Read the latest encrypted Credits rate so every Railway instance stays in sync."""
        raw = await secure_config.get_encrypted_setting(
            "PAYSTACK_NGN_PER_USD", self._settings().PAYSTACK_NGN_PER_USD or "1500"
        )
        try:
            rate = Decimal(str(raw))
        except Exception as exc:
            raise PaystackError("The saved Credits NGN-per-USD rate is invalid.") from exc
        if not rate.is_finite() or rate <= 0 or rate > Decimal("10000000"):
            raise PaystackError("The saved Credits NGN-per-USD rate is invalid.")
        return rate

    def is_enabled(self) -> bool:
        settings = self._settings()
        return bool(
            settings.PAYSTACK_ENABLED
            and str(settings.PAYSTACK_SECRET_KEY or "").strip()
            and str(settings.PAYSTACK_CUSTOMER_EMAIL or "").strip()
            and str(settings.PAYSTACK_NGN_PER_USD or "").strip()
        )

    def _require_ready(self, *, require_rate: bool = True) -> None:
        settings = self._settings()
        if not settings.PAYSTACK_ENABLED:
            raise PaystackError("Paystack Naira payments are currently unavailable.")
        if not self._secret():
            raise PaystackError("Paystack Secret Key has not been configured.")
        email = str(settings.PAYSTACK_CUSTOMER_EMAIL or "").strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise PaystackError("The Paystack business email has not been configured.")
        if require_rate:
            self._rate()

    def _headers(self) -> dict[str, str]:
        secret = self._secret()
        if not secret:
            raise PaystackError("Paystack Secret Key has not been configured.")
        return {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}

    def _customer_email(self, telegram_id: int) -> str:
        base = str(self._settings().PAYSTACK_CUSTOMER_EMAIL or "").strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", base):
            raise PaystackError("The Paystack business email has not been configured.")
        local, domain = base.rsplit("@", 1)
        local = local.split("+", 1)[0]
        suffix = re.sub(r"[^a-zA-Z0-9-]", "", str(int(telegram_id)))
        return f"{local}+noyra-{suffix}@{domain}"

    async def test_connection(self) -> str:
        if not self._secret():
            raise PaystackError("Save the Paystack Secret Key first.")
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.get(f"{PAYSTACK_API}/balance", headers=self._headers())
            payload = response.json()
        except Exception as exc:
            raise PaystackError("Paystack could not be reached. Check the saved key and try again.") from exc
        if response.status_code >= 400 or not payload.get("status"):
            message = str(payload.get("message") or "Paystack rejected the connection test.")
            raise PaystackError(message[:240])
        return "Paystack API connection verified."

    async def _initialize(
        self, *, telegram_id: int, purpose: str, amount_ngn: int,
        credits: int | None = None, plan_id: str | None = None,
        subscription_intent_id: uuid.UUID | None = None,
        credit_purchase_whitelisted: bool = False,
        fixed_ngn_per_usd: Decimal | None = None,
        gas_quote_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        self._require_ready(require_rate=fixed_ngn_per_usd is None)
        if amount_ngn < 1:
            raise PaystackError("The calculated Naira amount is below the minimum payment.")
        payment_id = uuid.uuid4()
        reference = f"NOYRA-{payment_id.hex.upper()}"
        rate = Decimal(fixed_ngn_per_usd) if fixed_ngn_per_usd is not None else self._rate()
        if rate <= 0:
            raise PaystackError("The Naira conversion rate is invalid.")
        amount_kobo = int(amount_ngn) * 100
        expires_at = datetime.now(timezone.utc) + timedelta(hours=2)
        expires_at_text = expires_at.isoformat().replace("+00:00", "Z")
        metadata = {
            "noyra_payment_id": str(payment_id),
            "telegram_id": int(telegram_id),
            "purpose": purpose,
            "credits": int(credits) if credits is not None else None,
            "plan_id": plan_id,
            "credit_purchase_whitelisted": bool(credit_purchase_whitelisted),
            "gas_quote_id": str(gas_quote_id) if gas_quote_id else None,
        }
        # A newly opened Naira checkout replaces the previous checkout screen,
        # but old pending references remain verifiable if a transfer arrives late.
        await pool().execute(
            """UPDATE paystack_transactions SET checkout_active=FALSE,updated_at=NOW()
               WHERE telegram_id=$1 AND status='pending' AND checkout_active=TRUE""",
            int(telegram_id),
        )
        await pool().execute(
            """INSERT INTO paystack_transactions(
                 id,reference,telegram_id,purpose,credits,plan_id,subscription_intent_id,
                 amount_ngn,amount_kobo,ngn_per_usd,status,account_expires_at,credit_purchase_whitelisted,gas_quote_id
               ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'pending',$11,$12,$13)""",
            payment_id, reference, int(telegram_id), purpose, credits, plan_id,
            subscription_intent_id, Decimal(amount_ngn), amount_kobo, rate, expires_at,
            bool(credit_purchase_whitelisted), gas_quote_id,
        )
        body = {
            "email": self._customer_email(telegram_id),
            "amount": amount_kobo,
            "currency": "NGN",
            "reference": reference,
            "bank_transfer": {"account_expires_at": expires_at_text},
            "metadata": metadata,
        }
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                response = await client.post(
                    f"{PAYSTACK_API}/charge",
                    headers=self._headers(),
                    json=body,
                )
            try:
                payload = response.json()
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            data = payload.get("data") or {}
            if not isinstance(data, dict):
                data = {}
            diagnostics = _paystack_failure_diagnostics(payload)
            api_message = str(payload.get("message") or "").strip()
            api_status = bool(payload.get("status"))
            transfer_status = str(data.get("status") or "").strip()
            account_number = str(data.get("account_number") or "").strip()
            account_name = str(data.get("account_name") or "").strip()
            bank_name = str((data.get("bank") or {}).get("name") or "").strip()

            # Paystack's documented PwT success response says "Charge attempted"
            # and returns a pending_bank_transfer status plus account details.
            # Do not treat that message alone as an error or success: validate
            # the response body and the generated transfer account.
            account_ready = bool(
                api_status
                and transfer_status == "pending_bank_transfer"
                and account_number
                and account_name
                and bank_name
            )
            if not account_ready:
                logger.error(
                    "[PAYSTACK_PWT] Charge creation rejected http_status=%s "
                    "api_status=%s message=%r data_status=%r reference=%s "
                    "provider_code=%r provider_type=%r next_step=%r "
                    "data_message=%r gateway_response=%r error_code_mapping_not_found=%s",
                    response.status_code,
                    api_status,
                    api_message[:180],
                    transfer_status[:80],
                    reference,
                    diagnostics["code"],
                    diagnostics["type"],
                    diagnostics["next_step"],
                    diagnostics["data_message"],
                    diagnostics["gateway_response"],
                    diagnostics["error_code_mapping_not_found"],
                )
                # The in-Telegram bank-transfer account could not be generated.
                # Fall back to Paystack Hosted Checkout on the same Noyra payment
                # row, but with a fresh provider reference for safe verification.
                public_base_url = str(self._settings().PUBLIC_BASE_URL or "").strip().rstrip("/")
                # Use a fresh provider reference: the failed /charge attempt may
                # already have registered the original reference with Paystack.
                hosted_reference = f"NOYRA-HOSTED-{payment_id.hex.upper()}"
                hosted_body = {
                    "email": self._customer_email(telegram_id),
                    "amount": amount_kobo,
                    "currency": "NGN",
                    "reference": hosted_reference,
                    "metadata": metadata,
                }
                if public_base_url.startswith("https://"):
                    hosted_body["callback_url"] = f"{public_base_url}/payments/paystack/callback"
                try:
                    async with httpx.AsyncClient(timeout=25) as client:
                        hosted_response = await client.post(
                            f"{PAYSTACK_API}/transaction/initialize",
                            headers=self._headers(),
                            json=hosted_body,
                        )
                    try:
                        hosted_payload = hosted_response.json()
                    except Exception:
                        hosted_payload = {}
                    if not isinstance(hosted_payload, dict):
                        hosted_payload = {}
                    hosted_data = hosted_payload.get("data") or {}
                    if not isinstance(hosted_data, dict):
                        hosted_data = {}
                    authorization_url = str(hosted_data.get("authorization_url") or "").strip()
                    if hosted_response.status_code < 400 and hosted_payload.get("status") and authorization_url.startswith("https://"):
                        saved = await pool().fetchrow(
                            """UPDATE paystack_transactions
                               SET reference=$2,authorization_url=$3,updated_at=NOW()
                               WHERE id=$1 AND status='pending'
                               RETURNING reference""",
                            payment_id, hosted_reference, authorization_url,
                        )
                        if not saved:
                            raise PaystackError("The Noyra payment record is no longer pending.")
                        logger.info(
                            "[PAYSTACK_HOSTED] Fallback checkout generated for Noyra reference %s",
                            hosted_reference,
                        )
                        return {
                            "reference": hosted_reference,
                            "checkout_type": "hosted",
                            "authorization_url": authorization_url,
                            "amount_ngn": int(amount_ngn),
                            "amount_kobo": amount_kobo,
                        }
                    hosted_diagnostics = _paystack_failure_diagnostics(hosted_payload)
                    logger.error(
                        "[PAYSTACK_HOSTED] Fallback initialization failed http_status=%s "
                        "api_status=%s message=%r reference=%s provider_code=%r "
                        "provider_type=%r data_message=%r",
                        hosted_response.status_code,
                        bool(hosted_payload.get("status")),
                        str(hosted_payload.get("message") or "")[:180],
                        reference,
                        hosted_diagnostics.get("code", ""),
                        hosted_diagnostics.get("type", ""),
                        hosted_diagnostics.get("data_message", ""),
                    )
                except Exception:
                    logger.exception(
                        "[PAYSTACK_HOSTED] Fallback request failed for Noyra reference %s",
                        reference,
                    )
                # Keep the existing customer-facing unavailable message unchanged.
                raise PaystackError(
                    "Naira Pay is temporarily unavailable.\n\n"
                    "You can use Crypto Pay to purchase your credits."
                )
            account_number = str(data.get("account_number") or "").strip()
            account_name = str(data.get("account_name") or "").strip()
            bank_name = str((data.get("bank") or {}).get("name") or "").strip()
            if not account_number or not account_name or not bank_name:
                raise PaystackError("Paystack did not return complete bank-transfer account details. Check that Pay with Transfer is enabled for your account.")
            await pool().execute(
                """UPDATE paystack_transactions
                   SET account_name=$2,account_number=$3,bank_name=$4,
                       display_text=$5,updated_at=NOW()
                   WHERE id=$1 AND status='pending'""",
                payment_id, account_name, account_number, bank_name,
                str(data.get("display_text") or "Please transfer the exact amount to the account below."),
            )
        except Exception as exc:
            await pool().execute(
                "UPDATE paystack_transactions SET status='failed',updated_at=NOW() WHERE id=$1 AND status='pending'",
                payment_id,
            )
            if subscription_intent_id:
                await pool().execute(
                    "UPDATE naira_subscription_intents SET status='cancelled' WHERE id=$1 AND status='pending'",
                    subscription_intent_id,
                )
            if isinstance(exc, PaystackError):
                raise
            raise PaystackError(
                "Naira Pay is temporarily unavailable.\n\n"
                "You can use Crypto Pay to purchase your credits."
            ) from exc
        return {
            "reference": reference,
            "checkout_type": "bank_transfer",
            "account_name": account_name,
            "account_number": account_number,
            "bank_name": bank_name,
            "account_expires_at": expires_at,
            "amount_ngn": int(amount_ngn),
            "amount_kobo": amount_kobo,
            "display_text": str(data.get("display_text") or ""),
        }

    async def create_credit_checkout(self, telegram_id: int, credits: int) -> dict[str, Any]:
        self._require_ready()
        credits_rate = await self._current_rate()
        credits = int(credits)
        if credits < 1 or credits > 100_000_000:
            raise PaystackError("The credit amount is invalid.")
        credits_per_usd = max(1, int(self._settings().CREDITS_PER_USD))
        special_price = await credit_purchase_ngn_per_credit(int(telegram_id))
        amount = (
            Decimal(credits) * special_price
            if special_price is not None
            else Decimal(credits) / Decimal(credits_per_usd) * credits_rate
        )
        amount_ngn = int(amount.to_integral_value(rounding=ROUND_CEILING))
        return await self._initialize(
            telegram_id=int(telegram_id), purpose="credits",
            amount_ngn=amount_ngn, credits=credits,
            credit_purchase_whitelisted=special_price is not None,
            fixed_ngn_per_usd=credits_rate,
        )

    async def create_gas_checkout(
        self, telegram_id: int, amount_ngn: int, *, rate: Decimal | None = None
    ) -> dict[str, Any]:
        """Create a Naira Gas deposit using and snapshotting the selected Gas rate."""
        self._require_ready(require_rate=False)
        gas_rate = Decimal(str(rate)) if rate is not None else await gas_naira_per_usd()
        if not gas_rate.is_finite() or gas_rate <= 0 or gas_rate > Decimal("10000000"):
            raise PaystackError("The saved Gas NGN-per-USD rate is invalid.")
        amount_ngn = int(amount_ngn)
        if amount_ngn < 1 or amount_ngn > 100_000_000:
            raise PaystackError("Enter a Naira amount between ₦1 and ₦100,000,000.")
        return await self._initialize(
            telegram_id=int(telegram_id),
            purpose="gas",
            amount_ngn=amount_ngn,
            fixed_ngn_per_usd=gas_rate,
        )

    async def create_native_gas_checkout(self, telegram_id: int, quote_id: str, total_usd: Decimal) -> dict[str, Any]:
        """Create a Paystack checkout linked to one immutable native Gas quote."""
        self._require_ready(require_rate=False)
        gas_rate = await gas_naira_per_usd()
        amount_ngn = int((Decimal(str(total_usd)) * gas_rate).to_integral_value(rounding=ROUND_CEILING))
        if amount_ngn < 1 or amount_ngn > 100_000_000:
            raise PaystackError("The native Gas checkout amount is outside Paystack limits.")
        return await self._initialize(
            telegram_id=int(telegram_id), purpose="gas_native", amount_ngn=amount_ngn,
            gas_quote_id=uuid.UUID(str(quote_id)), fixed_ngn_per_usd=gas_rate,
        )

    async def create_subscription_checkout(self, telegram_id: int, plan_id: str) -> dict[str, Any]:
        self._require_ready()
        allowed = {"standard_1m", "standard_3m", "standard_6m"}
        if str(plan_id) not in allowed:
            raise PaystackError("That subscription plan is not available for Naira Pay.")
        plan = await subscriptions.get_plan(str(plan_id), active_only=True)
        if not plan or bool(plan.get("is_custom")):
            raise PaystackError("That subscription plan is no longer available.")
        credits_rate = await self._current_rate()
        amount_ngn = int(
            (Decimal(str(plan["price_usd"])) * credits_rate).to_integral_value(rounding=ROUND_CEILING)
        )
        intent = await subscriptions.create_naira_subscription_intent(
            int(telegram_id), str(plan_id), amount_ngn
        )
        try:
            checkout = await self._initialize(
                telegram_id=int(telegram_id), purpose="subscription",
                amount_ngn=amount_ngn, plan_id=str(plan_id),
                subscription_intent_id=uuid.UUID(str(intent["id"])),
                fixed_ngn_per_usd=credits_rate,
            )
        except Exception:
            await pool().execute(
                "UPDATE naira_subscription_intents SET status='cancelled' WHERE id=$1 AND status='pending'",
                intent["id"],
            )
            raise
        return {
            **checkout,
            "plan_name": str(plan["name"]),
            "duration_days": int(plan["duration_days"]),
        }

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool:
        signature = str(signature or "").strip()
        if not signature:
            return False
        secret = self._webhook_secret()
        if not secret:
            return False
        # Newer signed format: t=<unix timestamp>,v1=<hex signature>.
        if "t=" in signature and "v1=" in signature:
            try:
                parts = {}
                for item in signature.split(","):
                    key, value = item.strip().split("=", 1)
                    parts.setdefault(key, []).append(value)
                timestamp = parts["t"][0]
                signatures = parts.get("v1", [])
                import time
                if abs(int(time.time()) - int(timestamp)) > 300:
                    return False
                expected = hmac.new(
                    secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha512
                ).hexdigest()
                return any(hmac.compare_digest(expected, item.split(":")[-1].lower()) for item in signatures)
            except Exception:
                return False
        # Legacy Paystack webhook format signs the raw body with the API secret.
        legacy_secret = self._secret()
        if not legacy_secret:
            return False
        expected = hmac.new(legacy_secret.encode(), raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(expected, signature.lower())

    async def _verified_transaction(self, reference: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                response = await client.get(
                    f"{PAYSTACK_API}/transaction/verify/{reference}",
                    headers=self._headers(),
                )
            payload = response.json()
        except Exception as exc:
            raise PaystackError("Paystack transaction verification is temporarily unavailable.") from exc
        data = payload.get("data") or {}
        if response.status_code >= 400 or not payload.get("status"):
            raise PaystackError(str(payload.get("message") or "Paystack could not verify this payment.")[:240])
        if str(data.get("status") or "").lower() != "success":
            raise PaystackError("Paystack has not marked this transaction as successful.")
        if str(data.get("reference") or "") != reference:
            raise PaystackError("The verified Paystack reference does not match.")
        if str(data.get("currency") or "").upper() != "NGN":
            raise PaystackError("The verified payment is not in NGN.")
        return data

    async def close_expired_checkouts(self) -> int:
        """Close expired Naira checkout screens while preserving late-payment verification."""
        result = await pool().execute(
            """UPDATE paystack_transactions
               SET checkout_active=FALSE,updated_at=NOW()
               WHERE status='pending' AND checkout_active=TRUE
                 AND account_expires_at IS NOT NULL AND account_expires_at<=NOW()"""
        )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def close_checkout(self, telegram_id: int, reference: str) -> dict[str, Any]:
        """Close the active checkout UI without discarding late-payment verification."""
        row = await pool().fetchrow(
            """UPDATE paystack_transactions
               SET checkout_active=FALSE,updated_at=NOW()
               WHERE reference=$1 AND telegram_id=$2 AND status='pending' AND checkout_active=TRUE
               RETURNING purpose,credits,plan_id,status""",
            str(reference), int(telegram_id),
        )
        if row:
            return dict(row)
        row = await pool().fetchrow(
            """SELECT purpose,credits,plan_id,status FROM paystack_transactions
               WHERE reference=$1 AND telegram_id=$2""",
            str(reference), int(telegram_id),
        )
        if not row:
            raise PaystackError("That Naira checkout could not be found.")
        if str(row["status"]) == "paid":
            return dict(row)
        if str(row["status"]) != "pending":
            raise PaystackError("That Naira checkout is no longer active.")
        return dict(row)

    async def attach_checkout_message(self, reference: str, chat_id: int, message_id: int) -> None:
        await pool().execute(
            """UPDATE paystack_transactions
               SET checkout_chat_id=$2,checkout_message_id=$3,updated_at=NOW()
               WHERE reference=$1 AND status='pending'""",
            str(reference), int(chat_id), int(message_id),
        )

    async def _delete_paid_checkout_message(self, row, bot) -> bool:
        """Delete a paid checkout independently from the customer success notification."""
        if bot is None:
            return False
        reference = str(row["reference"])
        claimed = await pool().fetchrow(
            """UPDATE paystack_transactions
               SET checkout_delete_claimed_at=NOW(),updated_at=NOW()
               WHERE reference=$1 AND status='paid'
                 AND checkout_chat_id IS NOT NULL AND checkout_message_id IS NOT NULL
                 AND checkout_deleted_at IS NULL
                 AND (checkout_delete_claimed_at IS NULL
                      OR checkout_delete_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING checkout_chat_id,checkout_message_id""",
            reference,
        )
        if not claimed:
            return False
        try:
            await bot.delete_message(
                chat_id=int(claimed["checkout_chat_id"]),
                message_id=int(claimed["checkout_message_id"]),
            )
        except Exception as exc:
            # Telegram confirms the desired end state when the message is already gone.
            error_text = str(exc).lower()
            if "message to delete not found" not in error_text and "message_id_invalid" not in error_text:
                await pool().execute(
                    """UPDATE paystack_transactions
                       SET checkout_delete_claimed_at=NULL,updated_at=NOW()
                       WHERE reference=$1 AND checkout_deleted_at IS NULL""",
                    reference,
                )
                logger.warning("Could not delete completed Naira checkout message for %s; will retry", reference, exc_info=True)
                return False
        await pool().execute(
            """UPDATE paystack_transactions
               SET checkout_deleted_at=NOW(),checkout_delete_claimed_at=NULL,updated_at=NOW()
               WHERE reference=$1 AND checkout_deleted_at IS NULL""",
            reference,
        )
        logger.info("Deleted completed Naira checkout message for %s", reference)
        return True

    async def delete_unremoved_paid_checkout_messages(self, bot) -> int:
        """Retry deletion for every paid checkout whose original message is not confirmed deleted."""
        rows = await pool().fetch(
            """SELECT * FROM paystack_transactions
               WHERE status='paid' AND checkout_chat_id IS NOT NULL
                 AND checkout_message_id IS NOT NULL AND checkout_deleted_at IS NULL
               ORDER BY paid_at ASC LIMIT 200"""
        )
        deleted = 0
        for row in rows:
            if await self._delete_paid_checkout_message(row, bot):
                deleted += 1
        return deleted

    async def _notify_paid_transaction(self, row, bot) -> bool:
        if str(row["purpose"]) == "gas_native":
            # Native Gas gets its buyer receipt only after the chain transfer is confirmed.
            return False
        if bot is None:
            return False
        reference = str(row["reference"])
        claimed = await pool().fetchrow(
            """UPDATE paystack_transactions
               SET notification_claimed_at=NOW(),updated_at=NOW()
               WHERE reference=$1 AND notification_sent_at IS NULL
                 AND (notification_claimed_at IS NULL OR notification_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING *""",
            reference,
        )
        if not claimed:
            existing = await pool().fetchrow(
                "SELECT notification_sent_at FROM paystack_transactions WHERE reference=$1",
                reference,
            )
            return bool(existing and existing["notification_sent_at"])
        telegram_id = int(claimed["telegram_id"])
        try:
            await self._delete_paid_checkout_message(claimed, bot)
            if str(claimed["purpose"]) == "credits":
                credits = int(claimed["credits"] or 0)
                bonus_row = await pool().fetchrow(
                    "SELECT COALESCE(SUM(amount),0) AS bonus FROM credit_ledger WHERE reference=$1",
                    f"credit-purchase-bonus-50:payment:{reference}",
                )
                bonus = int(bonus_row["bonus"] or 0) if bonus_row else 0
                bonus_line = f"50% Bonus: <b>+{bonus:,} G•C</b>\n" if bonus > 0 else ""
                message = (
                    "<b>✓ Successful Purchase</b>\n\n"
                    "Your Naira Pay payment has been received successfully.\n\n"
                    f"Purchased: <b>{credits:,} credits</b>\n"
                    f"{bonus_line}"
                    f"Total credited: <b>{credits + bonus:,} credits</b>\n\n"
                    "Thank you for purchasing Noyra Credits!"
                )
            elif str(claimed["purpose"]) == "gas":
                amount_usd = naira_to_usd(Decimal(str(claimed["amount_ngn"])), rate=Decimal(str(claimed["ngn_per_usd"])))
                balance = await gas_service.get_balance(telegram_id)
                message = (
                    "<b>✓ Gas Deposit Confirmed</b>\n\n"
                    f"Added: <b>${amount_usd:,.2f} USD Gas</b>\n"
                    f"Available Gas: <b>${balance:,.2f} USD</b>\n\n"
                    "Your Naira deposit has been verified successfully."
                )
            else:
                message = (
                    "<b>✓ Successful Purchase</b>\n\n"
                    "Your Naira Pay subscription payment has been received successfully.\n"
                    "Your subscription is active."
                )
            keyboard = InlineKeyboardMarkup(inline_keyboard=(
                [[
                    InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success", text="My Gas", callback_data="gas:open"),
                ]] if str(claimed["purpose"]) == "gas" else [[
                    InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
                ]]
            ))
            await bot.send_message(telegram_id, message, parse_mode="HTML", reply_markup=keyboard)

            await pool().execute(
                """UPDATE paystack_transactions
                   SET notification_sent_at=NOW(),notification_claimed_at=NULL,updated_at=NOW()
                   WHERE reference=$1 AND notification_sent_at IS NULL""",
                reference,
            )
            return True
        except Exception:
            await pool().execute(
                """UPDATE paystack_transactions
                   SET notification_claimed_at=NULL,updated_at=NOW()
                   WHERE reference=$1 AND notification_sent_at IS NULL""",
                reference,
            )
            logger.warning("Paystack payment notification failed for Noyra user %s", telegram_id, exc_info=True)
            return False

    async def _notify_super_admin_paid(self, row, bot) -> bool:
        if bot is None:
            return False
        reference = str(row["reference"])
        claimed = await pool().fetchrow(
            """UPDATE paystack_transactions
               SET admin_notification_claimed_at=NOW(),updated_at=NOW()
               WHERE reference=$1 AND status='paid' AND admin_notification_sent_at IS NULL
                 AND (admin_notification_claimed_at IS NULL OR admin_notification_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING *""", reference,
        )
        if not claimed:
            return False
        telegram_id = int(claimed["telegram_id"])
        username = None
        try:
            chat = await bot.get_chat(telegram_id)
            username = str(getattr(chat, "username", "") or "").strip().lstrip("@") or None
        except Exception:
            logger.warning("Could not retrieve Telegram username for Naira payment user %s", telegram_id, exc_info=True)
        telegram_label = (
            f"@{html.escape(username)}" if username
            else f"Not set (ID: <code>{telegram_id}</code>)"
        )
        detail = (
            f"Purchased: <b>{int(claimed['credits'] or 0):,} credits</b>\n"
            if str(claimed["purpose"]) == "credits"
            else "Product: <b>USD Gas Deposit</b>\n"
            if str(claimed["purpose"]) == "gas"
            else "Product: <b>Native Gas Delivery</b>\n"
            if str(claimed["purpose"]) == "gas_native"
            else f"Plan: <b>{html.escape(str(claimed['plan_id'] or 'Subscription'))}</b>\n"
        )
        message = (
            "💳 <b>Naira Pay Purchase Confirmed</b>\n\n"
            f"Telegram: {telegram_label}\n{detail}"
            f"Amount: <b>₦{Decimal(str(claimed['amount_ngn'])):,.2f}</b>\n"
            f"Reference: <code>{html.escape(reference)}</code>"
        )
        admin_ids = list(self._settings().super_admin_ids)
        if not admin_ids:
            await pool().execute("UPDATE paystack_transactions SET admin_notification_claimed_at=NULL WHERE reference=$1", reference)
            return False
        all_sent = True
        for admin_id in admin_ids:
            try:
                await bot.send_message(int(admin_id), message, parse_mode="HTML")
            except Exception:
                all_sent = False
                logger.warning("Could not notify Super Admin %s about Naira payment %s", admin_id, reference, exc_info=True)
        if all_sent:
            await pool().execute(
                """UPDATE paystack_transactions SET admin_notification_sent_at=NOW(),
                   admin_notification_claimed_at=NULL,updated_at=NOW()
                   WHERE reference=$1 AND admin_notification_sent_at IS NULL""", reference,
            )
            return True
        await pool().execute("UPDATE paystack_transactions SET admin_notification_claimed_at=NULL WHERE reference=$1", reference)
        return False

    async def notify_unalerted_paid_transactions(self, bot) -> int:
        rows = await pool().fetch(
            """SELECT * FROM paystack_transactions WHERE status='paid'
               AND admin_notification_sent_at IS NULL ORDER BY paid_at DESC, reference DESC LIMIT 50"""
        )
        sent = 0
        for row in rows:
            if await self._notify_super_admin_paid(row, bot):
                sent += 1
        return sent

    async def notify_unnotified_paid_transactions(self, bot) -> int:
        rows = await pool().fetch(
            """SELECT * FROM paystack_transactions
               WHERE status='paid' AND notification_sent_at IS NULL AND purpose IN ('credits','gas')
               ORDER BY paid_at DESC, reference DESC LIMIT 50"""
        )
        sent = 0
        for row in rows:
            if await self._notify_paid_transaction(row, bot):
                sent += 1
        return sent

    async def process_reference(self, reference: str, bot=None) -> dict[str, Any]:
        reference = str(reference or "").strip()
        if not reference or len(reference) > 120:
            raise PaystackError("Invalid Paystack reference.")
        row = await pool().fetchrow("SELECT * FROM paystack_transactions WHERE reference=$1", reference)
        if not row:
            raise PaystackError("This Paystack reference is not linked to a Noyra checkout.")
        if str(row["status"]) == "paid":
            notified = await self._notify_paid_transaction(row, bot)
            admin_notified = await self._notify_super_admin_paid(row, bot)
            referral_commissions = await payment_service.notify_unalerted_referral_commissions(bot)
            return {"processed": True, "duplicate": True, "notification_sent": notified,
                    "admin_notification_sent": admin_notified,
                    "referral_commissions_notified": referral_commissions,
                    "telegram_id": int(row["telegram_id"])}

        verified = await self._verified_transaction(reference)
        expected_kobo = int(row["amount_kobo"])
        if int(verified.get("amount") or 0) != expected_kobo:
            raise PaystackError("The verified Paystack amount does not match this Noyra checkout.")
        metadata = verified.get("metadata") or {}
        if str(metadata.get("noyra_payment_id") or "") != str(row["id"]):
            raise PaystackError("The verified Paystack metadata does not match this Noyra checkout.")
        if int(metadata.get("telegram_id") or 0) != int(row["telegram_id"]):
            raise PaystackError("The verified payment user does not match this Noyra checkout.")

        telegram_id = int(row["telegram_id"])
        amount_ngn = Decimal(expected_kobo) / Decimal(100)
        activated_subscription = None
        credits = int(row["credits"] or 0)
        already_paid = False
        async with pool().acquire() as conn:
            async with conn.transaction():
                locked = await conn.fetchrow(
                    "SELECT * FROM paystack_transactions WHERE reference=$1 FOR UPDATE", reference
                )
                if not locked:
                    raise PaystackError("Noyra payment record disappeared during verification.")
                if str(locked["status"]) == "paid":
                    already_paid = True
                else:
                    if str(locked["status"]) != "pending":
                        raise PaystackError("This Noyra payment checkout is no longer pending.")
                    if str(locked["purpose"]) == "subscription":
                        if not locked["subscription_intent_id"]:
                            raise PaystackError("The subscription payment is missing its checkout intent.")
                        activated_subscription = await subscriptions.activate_naira_subscription_payment(
                            conn, telegram_id=telegram_id, amount_ngn=amount_ngn,
                            transaction_reference=reference, intent_id=locked["subscription_intent_id"],
                        )
                        if not activated_subscription:
                            raise PaystackError("The subscription checkout could not be matched. Contact Noyra Support.")
                    elif str(locked["purpose"]) == "gas_native":
                        if not locked["gas_quote_id"]:
                            raise PaystackError("The native Gas checkout is missing its quote link.")
                        quote = await conn.fetchrow(
                            "SELECT id,telegram_id,total_debit_usd,status FROM gas_purchase_quotes WHERE id=$1 FOR UPDATE",
                            locked["gas_quote_id"],
                        )
                        if not quote or int(quote["telegram_id"]) != telegram_id or str(quote["status"]) != "payment_pending":
                            raise PaystackError("This native Gas quote is no longer payable. Contact Noyra Support.")
                        expected_ngn = (Decimal(str(quote["total_debit_usd"])) * Decimal(str(locked["ngn_per_usd"]))).to_integral_value(rounding=ROUND_CEILING)
                        if Decimal(str(locked["amount_ngn"])) < expected_ngn:
                            raise PaystackError("The native Gas checkout amount does not cover its saved quote.")
                    elif str(locked["purpose"]) == "gas":
                        await gas_service.credit_naira_after_verification(
                            conn, reference, telegram_id, amount_ngn
                        )
                    else:
                        await payment_service._credit_verified_payment(
                            conn, {"id": locked["id"], "telegram_id": telegram_id, "purpose": "credits",
                                   "credit_purchase_whitelisted": bool(locked["credit_purchase_whitelisted"])},
                            reference, amount_ngn, credits, 0, "NGN",
                        )
                    await conn.execute(
                        """UPDATE paystack_transactions
                           SET status='paid',paystack_transaction_id=$2,verified_payload=$3::jsonb,
                               paid_at=NOW(),updated_at=NOW() WHERE reference=$1""",
                        reference, int(verified["id"]) if verified.get("id") is not None else None,
                        json.dumps(verified),
                    )
        current = await pool().fetchrow("SELECT * FROM paystack_transactions WHERE reference=$1", reference)
        notified = await self._notify_paid_transaction(current, bot)
        admin_notified = await self._notify_super_admin_paid(current, bot)
        referral_commissions = await payment_service.notify_unalerted_referral_commissions(bot)
        return {
            "processed": True, "duplicate": already_paid, "notification_sent": notified,
            "admin_notification_sent": admin_notified,
            "referral_commissions_notified": referral_commissions,
            "telegram_id": telegram_id, "credits": 0 if activated_subscription else credits,
            "subscription": activated_subscription, "amount_ngn": str(amount_ngn),
        }


paystack_service = PaystackService()
