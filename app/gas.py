from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

from .db import pool


NGN_PER_USD = Decimal("1600")
USD_QUANTUM = Decimal("0.00000001")


class GasError(ValueError):
    """Raised when a Gas balance operation cannot be completed safely."""


def normalize_usd(value: Decimal | int | str) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(USD_QUANTUM, rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("Enter a valid USD amount.") from exc
    if not amount.is_finite() or amount <= 0:
        raise GasError("The USD amount must be greater than zero.")
    return amount


def naira_to_usd(amount_ngn: Decimal | int | str) -> Decimal:
    try:
        naira = Decimal(str(amount_ngn))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GasError("Enter a valid Naira amount.") from exc
    if not naira.is_finite() or naira <= 0:
        raise GasError("The Naira amount must be greater than zero.")
    return (naira / NGN_PER_USD).quantize(USD_QUANTUM, rounding=ROUND_DOWN)


class GasService:
    """USD-denominated Gas balance, fully isolated from Noyra Credits."""

    async def get_balance(self, telegram_id: int) -> Decimal:
        row = await pool().fetchrow(
            """INSERT INTO gas_accounts(telegram_id) VALUES($1)
               ON CONFLICT(telegram_id) DO UPDATE SET updated_at=gas_accounts.updated_at
               RETURNING balance_usd""",
            int(telegram_id),
        )
        return Decimal(str(row["balance_usd"]))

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
        """Credit a verified Naira Gas payment at the fixed ₦1,600 per USD rate."""
        naira = Decimal(str(amount_ngn))
        payment = await conn.fetchrow(
            """SELECT reference,telegram_id,purpose,amount_kobo,status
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
        amount_usd = naira_to_usd(naira)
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
                "ngn_per_usd": str(NGN_PER_USD),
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
