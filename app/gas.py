from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_CEILING, ROUND_HALF_UP
from typing import Any

from .config import get_settings
from .db import pool
from . import gas_readiness, secure_config


NGN_PER_USD = Decimal("1600")  # Backward-compatible default; runtime conversion uses GAS_NGN_PER_USD.
USD_QUANTUM = Decimal("0.00000001")


async def gas_naira_per_usd() -> Decimal:
    """Read the latest Super Admin-managed Gas NGN/USD rate from Neon."""
    raw_value = await secure_config.get_encrypted_setting(
        "GAS_NGN_PER_USD", get_settings().GAS_NGN_PER_USD or "1600"
    )
    raw = str(raw_value or "1600").strip()
    try:
        rate = Decimal(raw)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("The saved Gas NGN-per-USD rate is invalid.") from exc
    if not rate.is_finite() or rate <= 0 or rate > Decimal("10000000"):
        raise GasError("The saved Gas NGN-per-USD rate is invalid.")
    return rate


class GasError(ValueError):
    """Raised when a Gas balance operation cannot be completed safely."""


def format_native_amount(value: Decimal | int | str) -> str:
    """Format native-token amounts compactly without rounding tiny values to zero."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("Enter a valid native-token amount.") from exc
    if not amount.is_finite():
        raise GasError("Enter a finite native-token amount.")
    if amount == 0:
        return "0.00"
    # Keep at least the first significant decimal digit for values below 0.01.
    places = max(2, -amount.adjusted())
    quantum = Decimal(1).scaleb(-places)
    return f"{amount.quantize(quantum, rounding=ROUND_HALF_UP):,.{places}f}"


def normalize_usd(value: Decimal | int | str) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(USD_QUANTUM, rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("Enter a valid USD amount.") from exc
    if not amount.is_finite() or amount <= 0:
        raise GasError("The USD amount must be greater than zero.")
    return amount


def naira_to_usd(amount_ngn: Decimal | int | str, *, rate: Decimal | int | str | None = None) -> Decimal:
    try:
        naira = Decimal(str(amount_ngn))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("Enter a valid Naira amount.") from exc
    if not naira.is_finite() or naira <= 0:
        raise GasError("The Naira amount must be greater than zero.")
    # Keep this pure/synchronous: checkout creation resolves the encrypted live rate
    # asynchronously and passes its immutable snapshot explicitly. The constant is
    # only the backwards-compatible fallback for legacy callers and unit tests.
    effective_rate = NGN_PER_USD if rate is None else Decimal(str(rate))
    if not effective_rate.is_finite() or effective_rate <= 0 or effective_rate > Decimal("10000000"):
        raise GasError("The saved Gas NGN-per-USD rate is invalid.")
    return (naira / effective_rate).quantize(USD_QUANTUM, rounding=ROUND_DOWN)


class GasService:
    """USD-denominated Gas balance, fully isolated from Noyra Credits."""

    @staticmethod
    def _test_mode_enabled(telegram_id: int | None = None) -> bool:
        settings = get_settings()
        return bool(
            settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY
            and (telegram_id is None or int(telegram_id) in settings.super_admin_ids)
        )

    @staticmethod
    def _is_testnet_quote(quote: Any) -> bool:
        # zkSync Era Testnet (312) settles in ETH but is not Ethereum Sepolia.
        expected_chain_ids = {"ETH": {11155111, 312}, "BNB": {97}, "SOL": {101}, "TON": {-3}, "TRX": {2494104990}, "SUI": {0x4C78ADAC}, "APT": {2}, "NEAR": {-1}}
        asset = str(quote.get("asset") or "").upper()
        try:
            return asset in expected_chain_ids and int(quote.get("chain_id")) in expected_chain_ids[asset]
        except (TypeError, ValueError):
            return False

    @staticmethod
    async def _readiness_guard(
        quote: Any, stage: str, telegram_id: int | None, conn: Any = None, *, has_broadcast: bool = False,
    ) -> None:
        """Fail-closed readiness gate for the Coming Soon networks; no-op for live networks."""
        try:
            await gas_readiness.guard(
                str(quote.get("asset") or ""), quote.get("chain_id"), stage,
                telegram_id=telegram_id, conn=conn, has_broadcast=has_broadcast,
            )
        except gas_readiness.ReadinessError as exc:
            raise GasError(str(exc)) from exc

    async def get_balance(self, telegram_id: int) -> Decimal:
        test_mode = self._test_mode_enabled(telegram_id)
        accounts_table = "gas_test_accounts" if test_mode else "gas_accounts"
        row = await pool().fetchrow(
            f"""INSERT INTO {accounts_table}(telegram_id) VALUES($1)
                ON CONFLICT(telegram_id) DO UPDATE SET updated_at={accounts_table}.updated_at
                RETURNING balance_usd""",
            int(telegram_id),
        )
        return Decimal(str(row["balance_usd"]))

    async def grant_test_credit(self, telegram_id: int, amount_usd: Decimal | int | str) -> Decimal:
        """Grant test funds only to the isolated test account and ledger."""
        if not get_settings().GAS_TEST_CREDITS_ENABLED or not self._test_mode_enabled(telegram_id):
            raise GasError("Test USD Gas credits are not enabled in testnet-only mode.")
        amount = normalize_usd(amount_usd)
        if amount > Decimal("1000"):
            raise GasError("A test credit grant cannot exceed $1,000.")
        reference = f"gas-test-credit:{int(telegram_id)}:{uuid.uuid4()}"
        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO gas_test_accounts(telegram_id) VALUES($1) ON CONFLICT(telegram_id) DO NOTHING",
                    int(telegram_id),
                )
                account = await conn.fetchrow(
                    "SELECT balance_usd FROM gas_test_accounts WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                new_balance = Decimal(str(account["balance_usd"])) + amount
                await conn.execute(
                    "UPDATE gas_test_accounts SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), new_balance,
                )
                await conn.execute(
                    """INSERT INTO gas_test_ledger(
                           telegram_id,amount_usd,balance_after_usd,entry_type,
                           reference,description,metadata
                       ) VALUES($1,$2,$3,'adjustment',$4,$5,$6::jsonb)""",
                    int(telegram_id), amount, new_balance, reference,
                    "Super Admin testnet USD Gas credit",
                    json.dumps({
                        "test_only": True,
                        "grant_type": "super_admin_test_credit",
                        "telegram_id": int(telegram_id),
                        "amount_usd": str(amount),
                    }),
                )
                return new_balance

    async def persist_purchase_quote(
        self,
        telegram_id: int,
        quote: Any,
        destination_address: str,
        *,
        chain_id: int | None = None,
        gas_limit: int | None = None,
        max_fee_per_gas: int | None = None,
        wallet_address: str | None = None,
        explorer_url: str | None = None,
        session_id: str | None = None,
        session_expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a 60-second quote inside a maximum 15-minute owner-bound session."""
        destination = str(destination_address or "").strip()
        if not destination:
            raise GasError("Enter a destination wallet address.")
        await self._readiness_guard(
            {"asset": str(quote.asset), "chain_id": chain_id}, "quote", telegram_id,
        )
        quote_id = uuid.uuid4()
        normalized_session_id = uuid.UUID(str(session_id)) if session_id else uuid.uuid4()
        session_deadline = session_expires_at or (quote.quoted_at + timedelta(minutes=15))
        if session_deadline.tzinfo is None:
            session_deadline = session_deadline.replace(tzinfo=timezone.utc)
        session_deadline = session_deadline.astimezone(timezone.utc)
        quote_expiry = min(quote.expires_at, session_deadline)
        row = await pool().fetchrow(
            """INSERT INTO gas_purchase_quotes(
                   id,telegram_id,asset,network,chain_id,destination_address,
                   wallet_address,explorer_url,requested_usd,service_fee_usd,network_fee_usd,total_debit_usd,
                   market_price_usd,native_amount,native_network_fee,gas_limit,
                   max_fee_per_gas,session_id,quoted_at,expires_at,session_expires_at
               ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21)
               RETURNING *""",
            quote_id, int(telegram_id), str(quote.asset), str(quote.network),
            int(chain_id) if chain_id is not None else None, destination,
            str(wallet_address or ""), str(explorer_url or ""),
            quote.requested_usd, quote.service_fee_usd, quote.network_fee_usd,
            quote.total_debit_usd, quote.market_price_usd, quote.native_amount,
            quote.network_fee_native, int(gas_limit) if gas_limit is not None else None,
            int(max_fee_per_gas) if max_fee_per_gas is not None else None,
            normalized_session_id, quote.quoted_at, quote_expiry, session_deadline,
        )
        return dict(row)

    async def refresh_purchase_quote(
        self,
        telegram_id: int,
        quote_id: str,
        quote: Any,
        *,
        chain_id: int | None = None,
        gas_limit: int | None = None,
        max_fee_per_gas: int | None = None,
        wallet_address: str | None = None,
        explorer_url: str | None = None,
    ) -> dict[str, Any] | None:
        """Refresh an existing live quote in place without changing its ID or session."""
        row = await pool().fetchrow(
            """UPDATE gas_purchase_quotes
               SET network=$3,chain_id=$4,wallet_address=$5,explorer_url=$6,
                   service_fee_usd=$7,network_fee_usd=$8,total_debit_usd=$9,
                   market_price_usd=$10,native_amount=$11,native_network_fee=$12,
                   gas_limit=$13,max_fee_per_gas=$14,quoted_at=$15,
                   expires_at=LEAST($16,session_expires_at),updated_at=NOW()
               WHERE id=$1 AND telegram_id=$2 AND status='quoted'
                 AND session_expires_at>NOW()
               RETURNING *""",
            uuid.UUID(str(quote_id)), int(telegram_id), str(quote.network),
            int(chain_id) if chain_id is not None else None,
            str(wallet_address or ""), str(explorer_url or ""),
            quote.service_fee_usd, quote.network_fee_usd, quote.total_debit_usd,
            quote.market_price_usd, quote.native_amount, quote.network_fee_native,
            int(gas_limit) if gas_limit is not None else None,
            int(max_fee_per_gas) if max_fee_per_gas is not None else None,
            quote.quoted_at, quote.expires_at,
        )
        return dict(row) if row else None

    async def get_purchase_quote(self, telegram_id: int, quote_id: str) -> dict[str, Any] | None:
        try:
            normalized_id = uuid.UUID(str(quote_id))
        except (TypeError, ValueError):
            return None
        row = await pool().fetchrow(
            "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2",
            normalized_id, int(telegram_id),
        )
        return dict(row) if row else None

    async def attach_quote_message(
        self, telegram_id: int, quote_id: str, chat_id: int, message_id: int
    ) -> bool:
        """Persist the Telegram message that displays a quote for restart recovery."""
        result = await pool().execute(
            """UPDATE gas_purchase_quotes
               SET telegram_chat_id=$3,telegram_message_id=$4,updated_at=NOW()
               WHERE id=$1 AND telegram_id=$2 AND status='quoted'
                 AND session_expires_at>NOW()""",
            uuid.UUID(str(quote_id)), int(telegram_id), int(chat_id), int(message_id),
        )
        return result.endswith("1")

    async def list_active_quote_messages(self, limit: int = 500) -> list[dict[str, Any]]:
        """Return active quote messages that can be resumed after a process restart."""
        rows = await pool().fetch(
            """SELECT * FROM gas_purchase_quotes
               WHERE status='quoted'
                 AND session_expires_at>NOW()
                 AND telegram_chat_id IS NOT NULL
                 AND telegram_message_id IS NOT NULL
               ORDER BY created_at ASC
               LIMIT $1""",
            max(1, min(int(limit), 1000)),
        )
        return [dict(row) for row in rows]

    async def begin_native_payment(self, telegram_id: int, quote_id: str) -> dict[str, Any]:
        """Lock a still-live quote for a linked Paystack checkout without debiting USD Gas."""
        normalized_id = uuid.UUID(str(quote_id))
        async with pool().acquire() as conn:
            async with conn.transaction():
                quote = await conn.fetchrow(
                    "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2 FOR UPDATE",
                    normalized_id, int(telegram_id),
                )
                if not quote or str(quote["status"]) != "quoted":
                    raise GasError("This Gas quote is no longer available.")
                await self._readiness_guard(quote, "confirm", telegram_id, conn)
                now = datetime.now(timezone.utc)
                deadline = quote.get("session_expires_at") or quote["expires_at"]
                if deadline <= now or quote["expires_at"] <= now:
                    raise GasError("This Gas quote has expired. Request a fresh quote.")
                updated = await conn.fetchrow(
                    """UPDATE gas_purchase_quotes
                       SET status='payment_pending',expires_at=NOW()+INTERVAL '2 hours',
                           session_expires_at=NOW()+INTERVAL '2 hours',updated_at=NOW()
                       WHERE id=$1 AND status='quoted' RETURNING *""",
                    normalized_id,
                )
                return dict(updated)

    async def release_uninitialized_native_payment(self, telegram_id: int, quote_id: str) -> None:
        """Restore a quote only when Paystack checkout initialization never produced a reference."""
        await pool().execute(
            """UPDATE gas_purchase_quotes
               SET status='quoted',expires_at=NOW()+INTERVAL '15 minutes',
                   session_expires_at=NOW()+INTERVAL '15 minutes',updated_at=NOW()
               WHERE id=$1 AND telegram_id=$2 AND status='payment_pending'
                 AND payment_reference IS NULL""",
            uuid.UUID(str(quote_id)), int(telegram_id),
        )

    async def attach_native_payment_reference(self, quote_id: str, reference: str) -> None:
        result = await pool().execute(
            """UPDATE gas_purchase_quotes SET payment_reference=$2,updated_at=NOW()
               WHERE id=$1 AND status='payment_pending'
                 AND (payment_reference IS NULL OR payment_reference=$2)""",
            uuid.UUID(str(quote_id)), str(reference),
        )
        if not result.endswith("1"):
            raise GasError("Could not link the Paystack checkout to this Gas quote.")

    async def reserve_paid_native_purchase(self, telegram_id: int, quote_id: str, reference: str) -> dict[str, Any]:
        """Atomically claim a verified Naira-paid quote; never debit the USD Gas wallet."""
        async with pool().acquire() as conn:
            async with conn.transaction():
                quote = await conn.fetchrow(
                    "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2 FOR UPDATE",
                    uuid.UUID(str(quote_id)), int(telegram_id),
                )
                if not quote or str(quote.get("payment_reference") or "") != str(reference):
                    raise GasError("The paid Gas quote does not match its Paystack reference.")
                if str(quote["status"]) in {"paid_reserved", "reserved", "broadcast", "completed"}:
                    return dict(quote)
                if str(quote["status"]) != "payment_pending":
                    raise GasError("The paid Gas quote is no longer available for delivery.")
                await self._readiness_guard(quote, "confirm", telegram_id, conn)
                updated = await conn.fetchrow(
                    """UPDATE gas_purchase_quotes SET status='paid_reserved',test_only=FALSE,
                       reconcile_claimed_at=NULL,updated_at=NOW()
                       WHERE id=$1 AND status='payment_pending' RETURNING *""",
                    uuid.UUID(str(quote_id)),
                )
                if not updated:
                    raise GasError("The paid Gas quote was already claimed.")
                return dict(updated)

    async def reserve_purchase(self, telegram_id: int, quote_id: str) -> dict[str, Any]:
        """Atomically reserve the quoted USD amount and create one immutable debit."""
        try:
            normalized_id = uuid.UUID(str(quote_id))
        except (TypeError, ValueError) as exc:
            raise GasError("This Gas quote is invalid.") from exc
        async with pool().acquire() as conn:
            async with conn.transaction():
                quote = await conn.fetchrow(
                    "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2 FOR UPDATE",
                    normalized_id, int(telegram_id),
                )
                if not quote:
                    raise GasError("This Gas quote could not be found.")
                status = str(quote["status"])
                if status in {"reserved", "broadcast", "completed"}:
                    return dict(quote)
                if status != "quoted":
                    raise GasError("This Gas quote is no longer available.")
                await self._readiness_guard(quote, "confirm", telegram_id, conn)
                now = datetime.now(timezone.utc)
                session_deadline = quote.get("session_expires_at") or quote["expires_at"]
                if quote["expires_at"] <= now or session_deadline <= now:
                    raise GasError("This Gas quote has expired. Request a fresh quote.")
                settings = get_settings()
                test_mode = self._test_mode_enabled(telegram_id)
                is_super_admin = int(telegram_id) in settings.super_admin_ids
                if settings.GAS_TEST_CREDITS_ENABLED and not test_mode and not is_super_admin:
                    raise GasError("Test credits are locked unless native purchases are enabled in testnet-only mode.")
                if test_mode and not self._is_testnet_quote(quote):
                    raise GasError("Test USD Gas can only pay for a verified testnet quote.")
                accounts_table = "gas_test_accounts" if test_mode else "gas_accounts"
                ledger_table = "gas_test_ledger" if test_mode else "gas_ledger"
                await conn.execute(
                    f"INSERT INTO {accounts_table}(telegram_id) VALUES($1) ON CONFLICT(telegram_id) DO NOTHING",
                    int(telegram_id),
                )
                account = await conn.fetchrow(
                    f"SELECT balance_usd FROM {accounts_table} WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                current = Decimal(str(account["balance_usd"]))
                debit = normalize_usd(quote["total_debit_usd"])
                if current < debit:
                    raise GasError("Insufficient USD Gas balance.")
                new_balance = current - debit
                await conn.execute(
                    f"UPDATE {accounts_table} SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), new_balance,
                )
                reference = f"gas-purchase:{normalized_id}"
                ledger_metadata = {
                    "quote_id": str(normalized_id),
                    "asset": str(quote["asset"]),
                    "network": str(quote["network"]),
                    "destination": str(quote["destination_address"]),
                    "requested_usd": str(quote["requested_usd"]),
                    "service_fee_usd": str(quote["service_fee_usd"]),
                    "network_fee_usd": str(quote["network_fee_usd"]),
                    "total_debit_usd": str(debit),
                    "test_only": test_mode,
                }
                await conn.execute(
                    f"""INSERT INTO {ledger_table}(
                           telegram_id,amount_usd,balance_after_usd,entry_type,
                           reference,description,metadata
                       ) VALUES($1,$2,$3,'gas_purchase',$4,$5,$6::jsonb)
                       ON CONFLICT(reference) DO NOTHING""",
                    int(telegram_id), -debit, new_balance, reference,
                    f"Noyra Gas purchase · {str(quote['asset'])}",
                    json.dumps(ledger_metadata),
                )
                updated = await conn.fetchrow(
                    """UPDATE gas_purchase_quotes
                       SET status='reserved',test_only=$2,updated_at=NOW()
                       WHERE id=$1 AND status='quoted'
                       RETURNING *""",
                    normalized_id, test_mode,
                )
                if not updated:
                    raise GasError("This Gas quote was already reserved.")
                return dict(updated)


    async def claim_stale_reserved_purchase_quotes(
        self, limit: int = 10, *, shard_id: int = 0, shard_count: int = 1
    ) -> list[dict[str, Any]]:
        """Claim old reservations that provably never reached transaction broadcast."""
        rows = await pool().fetch(
            """WITH candidates AS (
                   SELECT id FROM gas_purchase_quotes
                   WHERE tx_hash IS NULL AND payment_reference IS NULL
                     AND (
                         (status='reserved' AND updated_at < NOW()-INTERVAL '5 minutes')
                         OR (status='failed' AND (reconcile_claimed_at IS NULL OR reconcile_claimed_at < NOW()-INTERVAL '5 minutes'))
                     )
                     AND mod((hashtext(id::text)::bigint + 2147483648), $2)=$3
                   ORDER BY updated_at ASC
                   FOR UPDATE SKIP LOCKED
                   LIMIT $1
               )
               UPDATE gas_purchase_quotes q
               SET status='failed',reconcile_claimed_at=NOW(),updated_at=NOW()
               FROM candidates c WHERE q.id=c.id
               RETURNING q.*""",
            max(1, min(int(limit), 50)), max(1, int(shard_count)), int(shard_id),
        )
        return [dict(row) for row in rows]

    async def list_unnotified_completed_purchases(
        self, limit: int = 20, *, shard_id: int = 0, shard_count: int = 1
    ) -> list[dict[str, Any]]:
        rows = await pool().fetch(
            """SELECT * FROM gas_purchase_quotes
               WHERE status='completed'
                 AND (buyer_notification_sent_at IS NULL OR admin_notification_sent_at IS NULL)
                 AND mod((hashtext(id::text)::bigint + 2147483648), $2)=$3
               ORDER BY updated_at ASC LIMIT $1""",
            max(1, min(int(limit), 50)), max(1, int(shard_count)), int(shard_id),
        )
        return [dict(row) for row in rows]

    async def claim_purchase_alert(self, quote_id: str, alert_type: str) -> bool:
        columns = {
            "buyer": ("buyer_notification_claimed_at", "buyer_notification_sent_at"),
            "admin": ("admin_notification_claimed_at", "admin_notification_sent_at"),
        }
        if alert_type not in columns:
            raise GasError("Unknown Gas purchase notification type.")
        claimed_column, sent_column = columns[alert_type]
        row = await pool().fetchrow(
            f"""UPDATE gas_purchase_quotes
                SET {claimed_column}=NOW(),updated_at=NOW()
                WHERE id=$1 AND status='completed' AND {sent_column} IS NULL
                  AND ({claimed_column} IS NULL OR {claimed_column} < NOW()-INTERVAL '5 minutes')
                RETURNING id""",
            uuid.UUID(str(quote_id)),
        )
        return bool(row)

    async def finish_purchase_alert(self, quote_id: str, alert_type: str, sent: bool) -> None:
        columns = {
            "buyer": ("buyer_notification_claimed_at", "buyer_notification_sent_at"),
            "admin": ("admin_notification_claimed_at", "admin_notification_sent_at"),
        }
        if alert_type not in columns:
            raise GasError("Unknown Gas purchase notification type.")
        claimed_column, sent_column = columns[alert_type]
        await pool().execute(
            f"""UPDATE gas_purchase_quotes
                SET {sent_column}=CASE WHEN $2 THEN NOW() ELSE {sent_column} END,
                    {claimed_column}=NULL,updated_at=NOW()
                WHERE id=$1""",
            uuid.UUID(str(quote_id)), bool(sent),
        )

    async def claim_purchase_for_reconciliation(self, telegram_id: int, quote_id: str) -> dict[str, Any] | None:
        try:
            normalized_id = uuid.UUID(str(quote_id))
        except (TypeError, ValueError):
            return None
        row = await pool().fetchrow(
            """UPDATE gas_purchase_quotes
               SET reconcile_claimed_at=NOW(),updated_at=NOW()
               WHERE id=$1 AND telegram_id=$2 AND status='broadcast'
                 AND (reconcile_claimed_at IS NULL OR reconcile_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING *""",
            normalized_id, int(telegram_id),
        )
        return dict(row) if row else None

    async def claim_pending_purchase_quotes(
        self, limit: int = 10, *, shard_id: int = 0, shard_count: int = 1
    ) -> list[dict[str, Any]]:
        rows = await pool().fetch(
            """WITH candidates AS (
                   SELECT id FROM gas_purchase_quotes
                   WHERE status='broadcast' AND updated_at < NOW()-INTERVAL '30 seconds'
                     AND (reconcile_claimed_at IS NULL OR reconcile_claimed_at < NOW()-INTERVAL '5 minutes')
                     AND mod((hashtext(id::text)::bigint + 2147483648), $2)=$3
                   ORDER BY updated_at ASC
                   FOR UPDATE SKIP LOCKED
                   LIMIT $1
               )
               UPDATE gas_purchase_quotes q
               SET reconcile_claimed_at=NOW(),updated_at=NOW()
               FROM candidates c WHERE q.id=c.id
               RETURNING q.*""",
            max(1, min(int(limit), 50)), max(1, int(shard_count)), int(shard_id),
        )
        return [dict(row) for row in rows]

    async def release_purchase_reconciliation_claim(self, telegram_id: int, quote_id: str) -> None:
        await pool().execute(
            """UPDATE gas_purchase_quotes SET reconcile_claimed_at=NULL,updated_at=NOW()
               WHERE id=$1 AND telegram_id=$2 AND status='broadcast'""",
            uuid.UUID(str(quote_id)), int(telegram_id),
        )

    async def cancel_purchase_quote(self, telegram_id: int, quote_id: str) -> bool:
        """Cancel every unreserved quote in the session; reserved purchases need reconciliation."""
        try:
            normalized_id = uuid.UUID(str(quote_id))
        except (TypeError, ValueError):
            return False
        row = await pool().fetchrow(
            """UPDATE gas_purchase_quotes
               SET status='expired',updated_at=NOW()
               WHERE telegram_id=$1 AND status='quoted'
                 AND session_id=(
                     SELECT session_id FROM gas_purchase_quotes
                     WHERE id=$2 AND telegram_id=$1
                 )
               RETURNING id""",
            int(telegram_id), normalized_id,
        )
        return bool(row)

    async def expire_purchase_quote_session(
        self, telegram_id: int, session_id: str
    ) -> dict[str, Any] | None:
        """Expire an entire quote session only after its persisted 15-minute deadline."""
        try:
            normalized_session_id = uuid.UUID(str(session_id))
        except (TypeError, ValueError):
            return None
        async with pool().acquire() as conn:
            async with conn.transaction():
                latest = await conn.fetchrow(
                    """SELECT * FROM gas_purchase_quotes
                       WHERE telegram_id=$1 AND session_id=$2
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
                    int(telegram_id), normalized_session_id,
                )
                if not latest or str(latest["status"]) != "quoted":
                    return None
                deadline = latest.get("session_expires_at") or latest["expires_at"]
                if deadline > datetime.now(timezone.utc):
                    return None
                await conn.execute(
                    """UPDATE gas_purchase_quotes
                       SET status='expired',updated_at=NOW()
                       WHERE telegram_id=$1 AND session_id=$2 AND status='quoted'""",
                    int(telegram_id), normalized_session_id,
                )
                return dict(latest)

    async def list_recent_purchases(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await pool().fetch(
            """SELECT id,telegram_id,asset,network,destination_address,requested_usd,
                      service_fee_usd,network_fee_usd,total_debit_usd,
                      COALESCE(actual_total_debit_usd,total_debit_usd) AS final_debit_usd,
                      native_amount,actual_network_fee_native,status,tx_hash,explorer_url,created_at,updated_at
               FROM gas_purchase_quotes
               WHERE status IN ('reserved','broadcast','completed','refunded','failed')
               ORDER BY created_at DESC LIMIT $1""",
            max(1, min(int(limit), 100)),
        )
        return [dict(row) for row in rows]

    async def mark_purchase_broadcast(
        self,
        telegram_id: int,
        quote_id: str,
        tx_hash: str,
        encrypted_signed_tx: str,
    ) -> dict[str, Any]:
        """Persist transaction identity and encrypted retry payload before broadcast."""
        tx = str(tx_hash or "").strip()
        signed = str(encrypted_signed_tx or "").strip()
        if not tx or not signed:
            raise GasError("A transaction hash and encrypted signed transaction are required.")
        async with pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """UPDATE gas_purchase_quotes
                       SET status='broadcast',tx_hash=$3,encrypted_signed_tx=$4,updated_at=NOW()
                       WHERE id=$1 AND telegram_id=$2 AND status IN ('reserved','paid_reserved','broadcast')
                         AND (tx_hash IS NULL OR tx_hash=$3)
                       RETURNING *""",
                    uuid.UUID(str(quote_id)), int(telegram_id), tx, signed,
                )
                if row:
                    # Raising here rolls the update back: nothing is persisted or broadcast.
                    await self._readiness_guard(row, "broadcast", telegram_id, conn)
        if not row:
            raise GasError("The Gas purchase cannot enter broadcast state.")
        return dict(row)

    async def complete_purchase(
        self,
        telegram_id: int,
        quote_id: str,
        tx_hash: str,
        actual_network_fee_native: Decimal | int | str,
    ) -> dict[str, Any]:
        """Settle the purchase and return any unused network-fee reservation."""
        normalized_id = uuid.UUID(str(quote_id))
        actual_fee_native = Decimal(str(actual_network_fee_native))
        if not actual_fee_native.is_finite() or actual_fee_native < 0:
            raise GasError("The confirmed network fee is invalid.")
        async with pool().acquire() as conn:
            async with conn.transaction():
                quote = await conn.fetchrow(
                    "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2 FOR UPDATE",
                    normalized_id, int(telegram_id),
                )
                if not quote:
                    raise GasError("This Gas purchase could not be found.")
                if str(quote["status"]) == "completed" and str(quote.get("tx_hash") or "") == str(tx_hash):
                    return dict(quote)
                await self._readiness_guard(
                    quote, "settlement", telegram_id, conn,
                    has_broadcast=str(quote["status"]) == "broadcast" and bool(quote.get("tx_hash")),
                )
                if str(quote["status"]) != "broadcast" or str(quote.get("tx_hash") or "") != str(tx_hash):
                    raise GasError("The Gas purchase is not in a verifiable broadcast state.")
                market_price = Decimal(str(quote["market_price_usd"]))
                actual_fee_usd = (actual_fee_native * market_price).quantize(
                    Decimal("0.00000001"), rounding=ROUND_CEILING
                )
                reserved_fee_usd = Decimal(str(quote["network_fee_usd"]))
                if actual_fee_usd > reserved_fee_usd:
                    raise GasError("The confirmed network fee exceeded the reserved quote; manual reconciliation is required.")
                fee_refund = reserved_fee_usd - actual_fee_usd
                actual_total = (
                    Decimal(str(quote["requested_usd"]))
                    + Decimal(str(quote["service_fee_usd"]))
                    + actual_fee_usd
                ).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
                if fee_refund > 0:
                    test_only = bool(quote.get("test_only", False))
                    accounts_table = "gas_test_accounts" if test_only else "gas_accounts"
                    ledger_table = "gas_test_ledger" if test_only else "gas_ledger"
                    await conn.execute(
                        f"INSERT INTO {accounts_table}(telegram_id) VALUES($1) ON CONFLICT(telegram_id) DO NOTHING",
                        int(telegram_id),
                    )
                    account = await conn.fetchrow(
                        f"SELECT balance_usd FROM {accounts_table} WHERE telegram_id=$1 FOR UPDATE",
                        int(telegram_id),
                    )
                    new_balance = Decimal(str(account["balance_usd"])) + fee_refund
                    await conn.execute(
                        f"UPDATE {accounts_table} SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
                        int(telegram_id), new_balance,
                    )
                    await conn.execute(
                        f"""INSERT INTO {ledger_table}(
                               telegram_id,amount_usd,balance_after_usd,entry_type,
                               reference,description,metadata
                           ) VALUES($1,$2,$3,'refund',$4,$5,$6::jsonb)
                           ON CONFLICT(reference) DO NOTHING""",
                        int(telegram_id), fee_refund, new_balance,
                        f"gas-network-fee-adjustment:{normalized_id}",
                        "Refund of unused Gas network-fee estimate",
                        json.dumps({
                            "quote_id": str(normalized_id),
                            "quoted_network_fee_usd": str(reserved_fee_usd),
                            "actual_network_fee_usd": str(actual_fee_usd),
                            "actual_network_fee_native": str(actual_fee_native),
                            "test_only": test_only,
                        }),
                    )
                row = await conn.fetchrow(
                    """UPDATE gas_purchase_quotes
                       SET status='completed',reconcile_claimed_at=NULL,actual_network_fee_native=$3,
                           actual_network_fee_usd=$4,actual_total_debit_usd=$5,
                           failure_reason=NULL,updated_at=NOW()
                       WHERE id=$1 AND telegram_id=$2 AND status='broadcast' AND tx_hash=$6
                       RETURNING *""",
                    normalized_id, int(telegram_id), actual_fee_native,
                    actual_fee_usd, actual_total, str(tx_hash),
                )
                if row:
                    return dict(row)
                raise GasError("Gas purchase settlement could not be saved.")

    async def refund_purchase(
        self,
        telegram_id: int,
        quote_id: str,
        reason: str,
        *,
        confirmed_failure: bool,
        actual_network_fee_native: Decimal | int | str = "0",
    ) -> Decimal:
        """Refund a reserved debit only after the chain adapter proves failure."""
        if not confirmed_failure:
            raise GasError("A refund requires a confirmed failed or safely unbroadcast transaction.")
        normalized_id = uuid.UUID(str(quote_id))
        async with pool().acquire() as conn:
            async with conn.transaction():
                quote = await conn.fetchrow(
                    "SELECT * FROM gas_purchase_quotes WHERE id=$1 AND telegram_id=$2 FOR UPDATE",
                    normalized_id, int(telegram_id),
                )
                if not quote:
                    raise GasError("This Gas purchase could not be found.")
                status = str(quote["status"])
                if quote.get("payment_reference"):
                    raise GasError("A Naira-paid native Gas order cannot be refunded as USD Gas. Use Paystack refund reconciliation.")
                test_only = bool(quote.get("test_only", False))
                accounts_table = "gas_test_accounts" if test_only else "gas_accounts"
                ledger_table = "gas_test_ledger" if test_only else "gas_ledger"
                if status == "refunded":
                    balance = await conn.fetchval(
                        f"SELECT balance_usd FROM {accounts_table} WHERE telegram_id=$1",
                        int(telegram_id),
                    )
                    return Decimal(str(balance or 0))
                if status == "completed":
                    raise GasError("A completed on-chain Gas purchase cannot be refunded automatically.")
                if status not in {"reserved", "broadcast", "failed"}:
                    raise GasError("This Gas purchase has no reserved balance to refund.")
                await conn.execute(
                    f"INSERT INTO {accounts_table}(telegram_id) VALUES($1) ON CONFLICT(telegram_id) DO NOTHING",
                    int(telegram_id),
                )
                account = await conn.fetchrow(
                    f"SELECT balance_usd FROM {accounts_table} WHERE telegram_id=$1 FOR UPDATE",
                    int(telegram_id),
                )
                actual_fee_native = Decimal(str(actual_network_fee_native))
                if not actual_fee_native.is_finite() or actual_fee_native < 0:
                    raise GasError("The confirmed failed-transaction fee is invalid.")
                actual_fee_usd = (actual_fee_native * Decimal(str(quote["market_price_usd"]))).quantize(
                    USD_QUANTUM, rounding=ROUND_CEILING
                )
                if actual_fee_usd > Decimal(str(quote["network_fee_usd"])):
                    raise GasError("The failed transaction fee exceeded the reserved network-fee quote.")
                refund_amount = normalize_usd(Decimal(str(quote["total_debit_usd"])) - actual_fee_usd)
                new_balance = Decimal(str(account["balance_usd"])) + refund_amount
                await conn.execute(
                    f"UPDATE {accounts_table} SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
                    int(telegram_id), new_balance,
                )
                await conn.execute(
                    f"""INSERT INTO {ledger_table}(
                           telegram_id,amount_usd,balance_after_usd,entry_type,
                           reference,description,metadata
                       ) VALUES($1,$2,$3,'refund',$4,$5,$6::jsonb)
                       ON CONFLICT(reference) DO NOTHING""",
                    int(telegram_id), refund_amount, new_balance,
                    f"gas-refund:{normalized_id}",
                    "Refund for failed Noyra Gas purchase",
                    json.dumps({
                        "quote_id": str(normalized_id),
                        "reason": str(reason)[:500],
                        "actual_network_fee_native": str(actual_fee_native),
                        "actual_network_fee_usd": str(actual_fee_usd),
                        "refunded_usd": str(refund_amount),
                        "test_only": test_only,
                    }),
                )
                await conn.execute(
                    """UPDATE gas_purchase_quotes
                       SET status='refunded',reconcile_claimed_at=NULL,actual_network_fee_native=$3,
                           actual_network_fee_usd=$4,actual_total_debit_usd=$4,
                           failure_reason=$2,encrypted_signed_tx=NULL,updated_at=NOW()
                       WHERE id=$1""",
                    normalized_id, str(reason)[:500], actual_fee_native, actual_fee_usd,
                )
                return new_balance

    async def credit_crypto_after_sweep(self, conn: Any, payment_id: int) -> Decimal:
        """Credit only a Gas crypto payment whose Treasury sweep is reconciled as swept."""
        payment = await conn.fetchrow(
            """SELECT p.id,p.telegram_id,p.amount,p.tx_hash,p.sweep_tx_hash,p.status,
                      pi.purpose,pi.token_symbol,pi.payment_method_id,pm.network_name
               FROM payments p
               JOIN payment_intents pi ON pi.id=p.intent_id
               JOIN payment_methods pm ON pm.id=p.payment_method_id
               WHERE p.id=$1
               FOR UPDATE OF p,pi""",
            int(payment_id),
        )
        if not payment or str(payment["purpose"] or "") != "gas":
            raise GasError("This is not a Noyra Gas crypto deposit.")
        if str(payment["status"]) != "swept" or not str(payment["sweep_tx_hash"] or "").strip():
            raise GasError("Gas can only be credited after the Treasury sweep succeeds.")
        amount_usd = normalize_usd(payment["amount"])
        telegram_id = int(payment["telegram_id"])
        await conn.execute(
            """INSERT INTO gas_accounts(telegram_id) VALUES($1)
               ON CONFLICT(telegram_id) DO NOTHING""",
            telegram_id,
        )
        account = await conn.fetchrow(
            "SELECT balance_usd FROM gas_accounts WHERE telegram_id=$1 FOR UPDATE",
            telegram_id,
        )
        existing = await conn.fetchrow(
            "SELECT id FROM gas_ledger WHERE source_payment_id=$1 OR reference=$2",
            int(payment_id), f"gas-crypto-payment:{int(payment_id)}",
        )
        if existing:
            return Decimal(str(account["balance_usd"]))
        new_balance = Decimal(str(account["balance_usd"])) + amount_usd
        await conn.execute(
            "UPDATE gas_accounts SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
            telegram_id, new_balance,
        )
        await conn.execute(
            """INSERT INTO gas_ledger(
                   telegram_id,amount_usd,balance_after_usd,entry_type,reference,
                   source_payment_id,description,metadata
               ) VALUES($1,$2,$3,'crypto_deposit',$4,$5,$6,$7::jsonb)""",
            telegram_id, amount_usd, new_balance,
            f"gas-crypto-payment:{int(payment_id)}", int(payment_id),
            f"Gas deposit · {str(payment['token_symbol'])} on {str(payment['network_name'])}",
            json.dumps({
                "payment_id": int(payment_id),
                "incoming_tx_hash": str(payment["tx_hash"]),
                "sweep_tx_hash": str(payment["sweep_tx_hash"]),
                "token": str(payment["token_symbol"]),
                "network": str(payment["network_name"]),
                "credited_usd": str(amount_usd),
            }),
        )
        return new_balance

    async def credit_naira_after_verification(
        self, conn: Any, reference: str, telegram_id: int, amount_ngn: Decimal | int | str
    ) -> Decimal:
        """Credit a verified Naira Gas payment using its original checkout rate snapshot."""
        naira = Decimal(str(amount_ngn))
        payment = await conn.fetchrow(
            """SELECT reference,telegram_id,purpose,amount_kobo,ngn_per_usd,status
               FROM paystack_transactions WHERE reference=$1 FOR UPDATE""",
            str(reference),
        )
        if not payment or str(payment["purpose"] or "") != "gas":
            raise GasError("This is not a Noyra Gas Naira deposit.")
        if int(payment["telegram_id"]) != int(telegram_id):
            raise GasError("The Naira payment belongs to another account.")
        if str(payment["status"]) != "pending":
            raise GasError("This Naira Gas payment is no longer pending.")
        if naira != Decimal(int(payment["amount_kobo"])) / Decimal(100):
            raise GasError("The verified Naira amount does not match the checkout.")
        checkout_rate = Decimal(str(payment["ngn_per_usd"]))
        amount_usd = naira_to_usd(naira, rate=checkout_rate)
        await conn.execute(
            """INSERT INTO gas_accounts(telegram_id) VALUES($1)
               ON CONFLICT(telegram_id) DO NOTHING""",
            int(telegram_id),
        )
        account = await conn.fetchrow(
            "SELECT balance_usd FROM gas_accounts WHERE telegram_id=$1 FOR UPDATE",
            int(telegram_id),
        )
        ledger_reference = f"gas-naira-payment:{str(reference)}"
        existing = await conn.fetchrow(
            "SELECT id FROM gas_ledger WHERE reference=$1", ledger_reference
        )
        if existing:
            return Decimal(str(account["balance_usd"]))
        new_balance = Decimal(str(account["balance_usd"])) + amount_usd
        await conn.execute(
            "UPDATE gas_accounts SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
            int(telegram_id), new_balance,
        )
        await conn.execute(
            """INSERT INTO gas_ledger(
                   telegram_id,amount_usd,balance_after_usd,entry_type,reference,
                   description,metadata
               ) VALUES($1,$2,$3,'naira_deposit',$4,$5,$6::jsonb)""",
            int(telegram_id), amount_usd, new_balance, ledger_reference,
            "Naira Gas deposit",
            json.dumps({
                "paystack_reference": str(reference),
                "amount_ngn": str(naira),
                "ngn_per_usd": str(checkout_rate),
                "credited_usd": str(amount_usd),
            }),
        )
        return new_balance

    async def debit_for_purchase(
        self, conn: Any, telegram_id: int, amount_usd: Decimal | int | str,
        reference: str, description: str, metadata: dict[str, Any] | None = None,
    ) -> Decimal:
        """Atomically debit Gas for a fulfilled native-token purchase."""
        amount = normalize_usd(amount_usd)
        ref = str(reference or "").strip()
        if not ref:
            raise GasError("A unique Gas purchase reference is required.")
        await conn.execute(
            """INSERT INTO gas_accounts(telegram_id) VALUES($1)
               ON CONFLICT(telegram_id) DO NOTHING""",
            int(telegram_id),
        )
        account = await conn.fetchrow(
            "SELECT balance_usd FROM gas_accounts WHERE telegram_id=$1 FOR UPDATE",
            int(telegram_id),
        )
        existing = await conn.fetchrow(
            "SELECT balance_after_usd FROM gas_ledger WHERE reference=$1", ref
        )
        if existing:
            return Decimal(str(existing["balance_after_usd"]))
        current = Decimal(str(account["balance_usd"]))
        if current < amount:
            raise GasError("Insufficient Gas balance.")
        new_balance = current - amount
        await conn.execute(
            "UPDATE gas_accounts SET balance_usd=$2,updated_at=NOW() WHERE telegram_id=$1",
            int(telegram_id), new_balance,
        )
        await conn.execute(
            """INSERT INTO gas_ledger(
                   telegram_id,amount_usd,balance_after_usd,entry_type,reference,
                   description,metadata
               ) VALUES($1,$2,$3,'gas_purchase',$4,$5,$6::jsonb)""",
            int(telegram_id), -amount, new_balance, ref, str(description),
            json.dumps(metadata or {}),
        )
        return new_balance


gas_service = GasService()
