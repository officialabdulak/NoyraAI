from __future__ import annotations

import asyncio
import html
import hashlib
import hmac
import json
import logging
import re
import uuid
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings
from .db import pool
from .credit_pricing import is_credit_purchase_bonus_campaign_active, is_credit_purchase_whitelisted
from .payments import payment_service
from . import subscriptions

logger = logging.getLogger(__name__)
_config_lock = asyncio.Lock()


class VolbooError(RuntimeError):
    pass


class VolbooService:
    """Permanent Volboo virtual accounts and verified Naira crediting."""

    def _fernet(self) -> Fernet:
        key = get_settings().WALLET_ENCRYPTION_KEY.strip()
        if not key:
            raise VolbooError("Set WALLET_ENCRYPTION_KEY in Railway before saving Volboo credentials.")
        try:
            return Fernet(key.encode())
        except Exception as exc:
            raise VolbooError("WALLET_ENCRYPTION_KEY is not a valid Fernet key.") from exc

    async def _config_row(self):
        return await pool().fetchrow(
            "SELECT encrypted_config,enabled FROM volboo_config WHERE id=TRUE"
        )

    async def get_config(self) -> dict[str, Any] | None:
        row = await self._config_row()
        if not row:
            return None
        try:
            data = json.loads(self._fernet().decrypt(str(row["encrypted_config"]).encode()).decode())
        except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
            raise VolbooError("Saved Volboo settings cannot be decrypted. Check WALLET_ENCRYPTION_KEY.") from exc
        data["enabled"] = bool(row["enabled"])
        return data

    async def save_config(self, data: dict[str, Any]) -> None:
        required = ("api_key", "secret_key", "webhook_secret", "bvn", "phone",
                    "business_email", "first_name", "last_name", "ngn_per_usd", "base_url")
        if any(not str(data.get(key, "")).strip() for key in required):
            raise VolbooError("All Volboo configuration fields are required.")
        if not re.fullmatch(r"\d{11}", str(data["bvn"]).strip()):
            raise VolbooError("BVN must contain exactly 11 digits.")
        phone = re.sub(r"\D", "", str(data["phone"]))
        if len(phone) == 11 and phone.startswith("0"):
            phone = phone[1:]
        if not re.fullmatch(r"\d{10,15}", phone):
            raise VolbooError("Phone must contain 10 to 15 digits. For Nigerian numbers, enter 10 digits without the leading zero, or the 234 country code.")
        if "@" not in str(data["business_email"]):
            raise VolbooError("Enter a valid business email address.")
        for key, label in (("first_name", "First name"), ("last_name", "Last name")):
            value = str(data[key]).strip()
            if not re.fullmatch(r"[A-Za-z][A-Za-z '\\-]{0,59}", value):
                raise VolbooError(f"{label} must contain 2 to 60 letters, spaces, hyphens or apostrophes.")
        rate = Decimal(str(data["ngn_per_usd"]))
        if rate <= 0 or rate > Decimal("10000000"):
            raise VolbooError("NGN per USD must be a positive number.")
        base_url = str(data["base_url"]).strip().rstrip("/")
        if base_url not in {"https://api.volboo.com", "https://sandbox.volboo.com"}:
            raise VolbooError("Use https://api.volboo.com or https://sandbox.volboo.com.")
        clean = {key: str(data[key]).strip() for key in required}
        clean["base_url"] = base_url
        clean["phone"] = phone
        clean["ngn_per_usd"] = str(rate)
        encrypted = self._fernet().encrypt(json.dumps(clean, separators=(",", ":")).encode()).decode()
        await pool().execute(
            """INSERT INTO volboo_config(id,encrypted_config,enabled,updated_at)
               VALUES(TRUE,$1,FALSE,NOW())
               ON CONFLICT(id) DO UPDATE SET encrypted_config=EXCLUDED.encrypted_config,
                 enabled=FALSE,updated_at=NOW()""",
            encrypted,
        )

    async def set_enabled(self, enabled: bool) -> None:
        if enabled:
            config = await self.get_config()
            if not config:
                raise VolbooError("Configure Volboo first.")
            public_url = str(get_settings().PUBLIC_BASE_URL).strip().rstrip("/")
            if not public_url.startswith("https://"):
                raise VolbooError("Set PUBLIC_BASE_URL to your public HTTPS Railway domain before enabling Naira Pay.")
            await self.test_connection()
        await pool().execute(
            """UPDATE volboo_config SET enabled=$1,updated_at=NOW() WHERE id=TRUE""",
            bool(enabled),
        )

    async def is_enabled(self) -> bool:
        row = await self._config_row()
        return bool(row and row["enabled"])

    def _headers(self, config: dict[str, Any]) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "api-key": str(config["api_key"]),
            "secret-key": str(config["secret_key"]),
        }

    async def test_connection(self) -> str:
        config = await self.get_config()
        if not config:
            raise VolbooError("Configure Volboo first.")
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.request(
                "GET", f'{config["base_url"]}/v1/user_banks',
                headers=self._headers(config),
                json={"email": config["business_email"]},
            )
        try:
            payload = response.json()
        except Exception as exc:
            raise VolbooError(f"Volboo returned HTTP {response.status_code} without valid JSON.") from exc
        if response.status_code >= 400 or str(payload.get("status", "")).lower() != "success":
            raise VolbooError(str(payload.get("message") or "Volboo connection test failed.")[:300])
        return "Volboo API connection verified."

    def _user_email(self, base_email: str, user_id: str) -> str:
        local, domain = base_email.strip().rsplit("@", 1)
        local = local.split("+", 1)[0]
        safe_id = re.sub(r"[^a-zA-Z0-9-]", "", user_id.lower())
        return f"{local}+noyra-{safe_id}@{domain}"

    async def clear_all_accounts(self) -> int:
        """Clear every user's saved virtual-account mapping, preserving payment history and credits."""
        async with _config_lock:
            result = await pool().execute("DELETE FROM volboo_virtual_accounts")
        try:
            return int(str(result).rsplit(" ", 1)[-1])
        except (TypeError, ValueError):
            return 0

    async def get_or_create_account(self, telegram_id: int) -> dict[str, Any]:
        config = await self.get_config()
        if not config or not await self.is_enabled():
            raise VolbooError("Naira Pay is not available right now.")
        async with _config_lock:
            existing = await pool().fetchrow(
                "SELECT * FROM volboo_virtual_accounts WHERE telegram_id=$1",
                int(telegram_id),
            )
            if existing:
                return dict(existing)
            user = await pool().fetchrow(
                "SELECT user_id FROM user_accounts WHERE telegram_id=$1 AND account_status='active'",
                int(telegram_id),
            )
            if not user:
                raise VolbooError("Your Noyra account could not be found.")
            user_id = str(user["user_id"])
            # A fresh suffix prevents Volboo from returning a previously-created
            # static account after an unused local mapping has been cleared.
            account_token = uuid.uuid4().hex[:12]
            client_ref = f"noyra-{user_id.lower()}-{account_token}"
            email = self._user_email(
                str(config["business_email"]), f"{user_id}-{account_token}"
            )
            body = {
                "type": "static",
                "email": email,
                "ref": client_ref,
                "fname": "AI",
                "lname": "Noyra",
                "phone": int(config["phone"]),
                "bvn": int(config["bvn"]),
                "banks": ["9PSB"],
            }
            async with httpx.AsyncClient(timeout=35) as client:
                response = await client.post(
                    f'{config["base_url"]}/v2/create_account',
                    headers=self._headers(config),
                    json=body,
                )
            try:
                payload = response.json()
            except Exception as exc:
                raise VolbooError(f"Volboo returned HTTP {response.status_code} without valid JSON.") from exc
            results = payload.get("results") or []
            account = next((item for item in results if str(item.get("status", "")).lower() in {"created", "existing"}
                            and item.get("account_number") and item.get("vol_reference")), None)
            if not account and (response.status_code >= 400 or str(payload.get("status", "")).lower() != "success"):
                # Recover a previously-created account if Volboo accepted the first
                # request but the application did not persist its response.
                async with httpx.AsyncClient(timeout=25) as client:
                    lookup = await client.request(
                        "GET", f'{config["base_url"]}/v1/user_banks',
                        headers=self._headers(config), json={"email": email},
                    )
                try:
                    lookup_payload = lookup.json()
                except Exception:
                    lookup_payload = {}
                if lookup.status_code < 400 and str(lookup_payload.get("status", "")).lower() == "success":
                    account = next((item for item in (lookup_payload.get("data") or [])
                                    if str(item.get("client_reference") or "") == client_ref
                                    and item.get("account_number") and item.get("vol_reference")), None)
                if not account:
                    raise VolbooError(str(payload.get("message") or "Volboo could not create your virtual account.")[:300])
            if not account:
                reason = next((str(item.get("message")) for item in results if item.get("message")), "")
                raise VolbooError(reason or "Volboo did not return a usable 9PSB account.")
            saved = await pool().fetchrow(
                """INSERT INTO volboo_virtual_accounts(
                     telegram_id,client_reference,vol_reference,account_name,account_number,bank_name,email
                   ) VALUES($1,$2,$3,$4,$5,$6,$7)
                   ON CONFLICT(telegram_id) DO UPDATE SET
                     client_reference=EXCLUDED.client_reference,
                     vol_reference=EXCLUDED.vol_reference,
                     account_name=EXCLUDED.account_name,
                     account_number=EXCLUDED.account_number,
                     bank_name=EXCLUDED.bank_name,
                     email=EXCLUDED.email,
                     updated_at=NOW()
                   RETURNING *""",
                int(telegram_id), client_ref, str(account["vol_reference"]),
                str(account.get("account_name") or "Noyra AI"),
                str(account["account_number"]), str(account.get("bank_name") or "9PSB"), email,
            )
            return dict(saved)

    async def create_test_account(self, telegram_id: int) -> dict[str, Any]:
        """Create an unlinked Volboo account for Super Admin verification only."""
        config = await self.get_config()
        if not config or not await self.is_enabled():
            raise VolbooError("Configure and enable Naira Pay before generating a test account.")
        token = uuid.uuid4().hex[:12]
        test_id = f"test-{int(telegram_id)}-{token}"
        email = self._user_email(str(config["business_email"]), test_id)
        client_ref = f"noyra-test-{int(telegram_id)}-{token}"
        body = {
            "type": "static",
            "email": email,
            "ref": client_ref,
            "fname": "AI",
            "lname": "Noyra",
            "phone": int(config["phone"]),
            "bvn": int(config["bvn"]),
            "banks": ["9PSB"],
        }
        async with httpx.AsyncClient(timeout=35) as client:
            response = await client.post(
                f'{config["base_url"]}/v2/create_account',
                headers=self._headers(config),
                json=body,
            )
        try:
            payload = response.json()
        except Exception as exc:
            raise VolbooError(f"Volboo returned HTTP {response.status_code} without valid JSON.") from exc
        results = payload.get("results") or []
        account = next((item for item in results
                        if str(item.get("status", "")).lower() in {"created", "existing"}
                        and item.get("account_number") and item.get("vol_reference")), None)
        if not account:
            reason = next((str(item.get("message")) for item in results if item.get("message")), "")
            raise VolbooError(reason or str(payload.get("message") or "Volboo did not return a usable test account.")[:300])
        request_ref = str(payload.get("request_ref") or payload.get("ref") or client_ref)
        logger.info(
            "[VOLBOO] Test account response request_ref=%s client_ref=%s "
            "submitted_fname=%s submitted_lname=%s returned_account_name=%s bank=%s",
            request_ref, client_ref, body["fname"], body["lname"],
            str(account.get("account_name") or ""), str(account.get("bank_name") or "9PSB"),
        )
        return {
            "account_name": str(account.get("account_name") or ""),
            "account_number": str(account["account_number"]),
            "bank_name": str(account.get("bank_name") or "9PSB"),
            "client_reference": client_ref,
            "request_ref": request_ref,
            "submitted_fname": body["fname"],
            "submitted_lname": body["lname"],
            "response_status": str(payload.get("status") or ""),
            "email": email,
        }

    async def requested_amount_ngn(self, credits: int) -> int:
        config = await self.get_config()
        if not config:
            raise VolbooError("Volboo is not configured.")
        rate = Decimal(str(config["ngn_per_usd"]))
        credits_per_usd = max(1, int(get_settings().CREDITS_PER_USD))
        amount = (Decimal(int(credits)) / Decimal(credits_per_usd) * rate)
        return int(amount.to_integral_value(rounding=ROUND_CEILING))

    async def create_subscription_intent(self, telegram_id: int, plan_id: str) -> dict[str, Any]:
        config = await self.get_config()
        if not config or not await self.is_enabled():
            raise VolbooError("Naira Pay is not available right now.")
        plan = await pool().fetchrow(
            "SELECT * FROM subscription_plans WHERE id=$1 AND active=TRUE AND is_custom=FALSE",
            str(plan_id),
        )
        if not plan or str(plan_id) not in {"standard_1m", "standard_3m", "standard_6m"}:
            raise VolbooError("That subscription plan is not available for Naira Pay.")
        account = await self.get_or_create_account(int(telegram_id))
        base_amount = (
            Decimal(str(plan["price_usd"])) * Decimal(str(config["ngn_per_usd"]))
        ).to_integral_value(rounding=ROUND_CEILING)
        # A small unique naira suffix distinguishes subscription orders from
        # ordinary credit top-ups sent to the same permanent virtual account.
        unique_suffix = 10 + (uuid.uuid4().int % 90)
        amount_ngn = int(base_amount) + unique_suffix
        intent = await subscriptions.create_naira_subscription_intent(
            int(telegram_id), str(plan_id), amount_ngn
        )
        return {
            "account": account,
            "intent": intent,
            "amount_ngn": amount_ngn,
            "plan_name": str(plan["name"]),
            "price_usd": str(plan["price_usd"]),
            "duration_days": int(plan["duration_days"]),
        }

    async def receive_webhook(self, raw_body: bytes, signature: str) -> dict[str, Any]:
        config = await self.get_config()
        if not config:
            raise VolbooError("Volboo is not configured.")
        expected = hmac.new(
            str(config["webhook_secret"]).encode(), raw_body, hashlib.sha256
        ).hexdigest()
        supplied = (signature or "").strip().lower()
        if not supplied or not hmac.compare_digest(expected, supplied):
            raise VolbooError("Invalid webhook signature.")
        try:
            event = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise VolbooError("Invalid webhook JSON.") from exc
        if str(event.get("event") or "") != "payment.success":
            return {"accepted": True, "ignored": True}
        transaction_ref = str(event.get("transaction_reference") or "").strip()
        account_ref = str(event.get("acct_reference") or "").strip()
        if not transaction_ref or not account_ref:
            raise VolbooError("Webhook is missing its transaction or account reference.")
        account_snapshot = await pool().fetchrow(
            """SELECT telegram_id FROM volboo_virtual_accounts
               WHERE client_reference=$1 OR vol_reference=$1 LIMIT 1""",
            account_ref,
        )
        whitelist_snapshot = (
            await is_credit_purchase_whitelisted(int(account_snapshot["telegram_id"]))
            and not await is_credit_purchase_bonus_campaign_active()
            if account_snapshot else None
        )
        inserted = await pool().fetchrow(
            """INSERT INTO volboo_payment_events(
                   transaction_reference,account_reference,payload,status,credit_purchase_whitelisted
               ) VALUES($1,$2,$3::jsonb,'pending',$4)
               ON CONFLICT(transaction_reference) DO NOTHING
               RETURNING transaction_reference""",
            transaction_ref, account_ref, json.dumps(event), whitelist_snapshot,
        )
        if inserted:
            return {"accepted": True, "transaction_reference": transaction_ref, "queued": True}
        row = await pool().fetchrow(
            "SELECT status FROM volboo_payment_events WHERE transaction_reference=$1",
            transaction_ref,
        )
        return {"accepted": True, "duplicate": True, "transaction_reference": transaction_ref, "status": str(row["status"]) if row else "unknown"}

    async def ensure_purchase_alert_schema(self) -> None:
        await pool().execute("""ALTER TABLE volboo_payment_events
            ADD COLUMN IF NOT EXISTS admin_notification_claimed_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS admin_notification_sent_at TIMESTAMPTZ""")

    async def notify_unalerted_processed_events(self, bot) -> int:
        if bot is None:
            return 0
        await self.ensure_purchase_alert_schema()
        rows = await pool().fetch(
            """SELECT transaction_reference,telegram_id,amount_ngn,credited_credits,received_at
               FROM volboo_payment_events
               WHERE status='processed' AND telegram_id IS NOT NULL
                 AND COALESCE(credited_credits,0)>0
                 AND admin_notification_sent_at IS NULL
               ORDER BY processed_at DESC NULLS LAST, received_at DESC
               LIMIT 50"""
        )
        sent = 0
        admin_ids = list(get_settings().super_admin_ids)
        if not admin_ids:
            return 0
        for row in rows:
            reference = str(row["transaction_reference"])
            claimed = await pool().fetchrow(
                """UPDATE volboo_payment_events
                   SET admin_notification_claimed_at=NOW(),updated_at=NOW()
                   WHERE transaction_reference=$1 AND status='processed'
                     AND admin_notification_sent_at IS NULL
                     AND (admin_notification_claimed_at IS NULL
                          OR admin_notification_claimed_at < NOW()-INTERVAL '5 minutes')
                   RETURNING transaction_reference""",
                reference,
            )
            if not claimed:
                continue
            user_id = int(row["telegram_id"])
            credits = int(row["credited_credits"] or 0)
            amount = Decimal(str(row["amount_ngn"] or 0))
            message = (
                "<b>Naira Pay Purchase Confirmed</b>\n\n"
                f"Telegram ID: <code>{user_id}</code>\n"
                f"Purchased: <b>{credits:,} credits</b>\n"
                f"Amount: <b>₦{amount:,.2f}</b>\n"
                f"Reference: <code>{html.escape(reference)}</code>"
            )
            all_sent = True
            for admin_id in admin_ids:
                try:
                    await bot.send_message(int(admin_id), message, parse_mode="HTML")
                except Exception:
                    all_sent = False
                    logger.warning("[VOLBOO] Could not notify Super Admin %s for payment %s", admin_id, reference, exc_info=True)
            if all_sent:
                await pool().execute(
                    """UPDATE volboo_payment_events
                       SET admin_notification_sent_at=NOW(),admin_notification_claimed_at=NULL,updated_at=NOW()
                       WHERE transaction_reference=$1 AND admin_notification_sent_at IS NULL""",
                    reference,
                )
                sent += 1
            else:
                await pool().execute(
                    """UPDATE volboo_payment_events SET admin_notification_claimed_at=NULL,updated_at=NOW()
                       WHERE transaction_reference=$1 AND admin_notification_sent_at IS NULL""",
                    reference,
                )
        return sent

    async def process_event(self, transaction_ref: str) -> dict[str, Any]:
        config = await self.get_config()
        if not config:
            raise VolbooError("Volboo is not configured.")
        event_row = await pool().fetchrow(
            "SELECT * FROM volboo_payment_events WHERE transaction_reference=$1",
            transaction_ref,
        )
        if not event_row:
            raise VolbooError("Payment event was not found.")
        if str(event_row["status"]) == "processed":
            return {"processed": True, "duplicate": True}
        account_ref = str(event_row["account_reference"])
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.request(
                "GET", f'{config["base_url"]}/v1/transaction',
                headers=self._headers(config),
                json={"transaction_reference": transaction_ref},
            )
        try:
            verified = response.json()
        except Exception as exc:
            raise VolbooError("Volboo transaction verification returned invalid JSON.") from exc
        if response.status_code >= 400 or str(verified.get("status", "")).lower() != "success":
            raise VolbooError(str(verified.get("message") or "Volboo could not verify this transaction.")[:300])
        rows = verified.get("data") or []
        transaction = next((item for item in rows
                            if str(item.get("transaction_reference") or "") == transaction_ref), None)
        if not transaction:
            raise VolbooError("Verified transaction reference was not found in Volboo's response.")
        if str(transaction.get("status") or "").lower() not in {"completed", "success", "successful"}:
            raise VolbooError("Volboo transaction is not completed.")
        verified_account_ref = str(
            transaction.get("acct_reference") or transaction.get("client_reference") or ""
        )
        if verified_account_ref != account_ref:
            raise VolbooError("Verified transaction does not match the Noyra virtual account.")
        account = await pool().fetchrow(
            """SELECT telegram_id FROM volboo_virtual_accounts
               WHERE client_reference=$1 OR vol_reference=$2""",
            account_ref, str(transaction.get("acct_vol_reference") or ""),
        )
        if not account:
            raise VolbooError("The paid virtual account is not linked to a Noyra user.")
        amount = Decimal(str(transaction.get("amount") or "0"))
        if amount <= 0:
            raise VolbooError("Verified payment amount is invalid.")
        rate = Decimal(str(config["ngn_per_usd"]))
        credits_per_usd = max(1, int(get_settings().CREDITS_PER_USD))
        # Legacy events predate the snapshot column; keep them on the
        # standard rate rather than applying a later whitelist change retroactively.
        whitelist_snapshot = bool(event_row["credit_purchase_whitelisted"])
        credits = (
            int((amount / Decimal("1")).to_integral_value(rounding=ROUND_DOWN))
            if bool(whitelist_snapshot)
            else int((amount / rate * Decimal(credits_per_usd)).to_integral_value(rounding=ROUND_DOWN))
        )
        if credits < 1:
            raise VolbooError("Payment is below the minimum creditable amount.")
        user_id = int(account["telegram_id"])
        async with pool().acquire() as conn:
            async with conn.transaction():
                locked = await conn.fetchrow(
                    "SELECT status FROM volboo_payment_events WHERE transaction_reference=$1 FOR UPDATE",
                    transaction_ref,
                )
                if not locked or str(locked["status"]) == "processed":
                    return {"processed": True, "duplicate": True}
                activated_subscription = await subscriptions.activate_naira_subscription_payment(
                    conn, telegram_id=user_id, amount_ngn=amount,
                    transaction_reference=transaction_ref,
                )
                if not activated_subscription:
                    await payment_service._credit_verified_payment(
                        conn,
                        {"id": uuid.uuid4(), "telegram_id": user_id, "purpose": "credits",
                         "credit_purchase_whitelisted": whitelist_snapshot},
                        transaction_ref,
                        amount,
                        credits,
                        0,
                        "NGN",
                    )
                await conn.execute(
                    """UPDATE volboo_payment_events SET status='processed',telegram_id=$2,
                         amount_ngn=$3,credited_credits=$4,verified_payload=$5::jsonb,
                         processed_at=NOW(),updated_at=NOW()
                       WHERE transaction_reference=$1""",
                    transaction_ref, user_id, amount,
                    0 if activated_subscription else credits, json.dumps(transaction),
                )
        try:
            from .main import bot
            if activated_subscription:
                expiry = activated_subscription["expires_at"].strftime("%d %b %Y, %H:%M UTC")
                await bot.send_message(
                    user_id,
                    f"<b>Naira payment received — subscription activated</b>\n\n"
                    f"Plan: <b>{activated_subscription['plan_name']}</b>\n"
                    f"Amount: <b>₦{amount:,.2f}</b>\n"
                    f"Expires: <b>{expiry}</b>\n"
                    f"Reference: <code>{transaction_ref}</code>",
                    parse_mode="HTML",
                )
                for admin_id in get_settings().super_admin_ids:
                    try:
                        await bot.send_message(
                            int(admin_id),
                            f"<b>Naira subscription payment confirmed</b>\n\n"
                            f"Telegram ID: <code>{user_id}</code>\n"
                            f"Plan: <b>{activated_subscription['plan_name']}</b>\n"
                            f"Amount: <b>₦{amount:,.2f}</b>\n"
                            f"Reference: <code>{transaction_ref}</code>",
                            parse_mode="HTML",
                        )
                    except Exception:
                        logger.warning("[VOLBOO] Could not notify admin %s", admin_id, exc_info=True)
            else:
                bonus_row = await pool().fetchrow(
                    "SELECT COALESCE(SUM(amount),0) AS bonus FROM credit_ledger WHERE reference=$1",
                    f"credit-purchase-bonus-50:payment:{transaction_ref}",
                )
                bonus = int(bonus_row["bonus"] or 0) if bonus_row else 0
                bonus_line = f"50% Bonus: <b>+{bonus:,} G•C</b>\n" if bonus > 0 else ""
                total_credits = credits + bonus
                await bot.send_message(
                    user_id,
                    f"<b>Naira payment received</b>\n\n"
                    f"Amount: <b>₦{amount:,.2f}</b>\n"
                    f"Credits added: <b>{credits:,}</b>\n"
                    f"{bonus_line}"
                    f"Total credited: <b>{total_credits:,}</b>\n"
                    f"Reference: <code>{transaction_ref}</code>",
                    parse_mode="HTML",
                )
        except Exception:
            logger.warning("Volboo payment notification failed for Noyra user %s", user_id, exc_info=True)
        return {
            "processed": True, "telegram_id": user_id,
            "credits": 0 if activated_subscription else credits,
            "subscription": activated_subscription,
            "amount_ngn": str(amount),
        }


volboo_service = VolbooService()



async def volboo_event_worker() -> None:
    """Retry persisted Volboo events after transient verification or API failures."""
    logger.info("[VOLBOO] Payment event retry worker started")
    while True:
        try:
            rows = await pool().fetch(
                """SELECT transaction_reference FROM volboo_payment_events
                   WHERE status IN ('pending','failed') AND attempts < 5
                     AND updated_at < NOW()-INTERVAL '60 seconds'
                   ORDER BY received_at ASC LIMIT 10"""
            )
            for row in rows:
                reference = str(row["transaction_reference"])
                try:
                    await volboo_service.process_event(reference)
                except Exception as exc:
                    logger.warning("[VOLBOO] Retry failed for transaction %s: %s", reference, exc)
                    await pool().execute(
                        """UPDATE volboo_payment_events
                           SET status='failed',attempts=attempts+1,error_message=$2,updated_at=NOW()
                           WHERE transaction_reference=$1 AND status<>'processed'""",
                        reference, str(exc)[:500],
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[VOLBOO] Event retry worker iteration failed")
        await asyncio.sleep(30)
