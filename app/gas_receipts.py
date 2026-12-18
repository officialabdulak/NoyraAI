from __future__ import annotations

import secrets
from typing import Any

from .db import pool


async def ensure_schema() -> None:
    await pool().execute(
        """
        CREATE TABLE IF NOT EXISTS gas_purchase_receipts (
            quote_id UUID PRIMARY KEY REFERENCES gas_purchase_quotes(id) ON DELETE CASCADE,
            token TEXT NOT NULL UNIQUE,
            available_balance_usd NUMERIC(20,8) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_gas_purchase_receipts_created
        ON gas_purchase_receipts(created_at DESC);
        """
    )


async def get_or_create_receipt_token(quote_id: str, available_balance_usd: Any) -> str:
    await ensure_schema()
    token = secrets.token_urlsafe(32)
    row = await pool().fetchrow(
        """
        INSERT INTO gas_purchase_receipts(quote_id, token, available_balance_usd)
        SELECT id, $2, $3
        FROM gas_purchase_quotes
        WHERE id=$1 AND status='completed'
        ON CONFLICT(quote_id) DO UPDATE
            SET token=gas_purchase_receipts.token
        RETURNING token
        """,
        quote_id, token, available_balance_usd,
    )
    if not row:
        raise ValueError("A receipt can only be created for a completed Gas purchase.")
    return str(row["token"])


async def get_receipt(token: str) -> dict[str, Any] | None:
    await ensure_schema()
    row = await pool().fetchrow(
        """
        SELECT q.asset, q.network, q.destination_address, q.native_amount,
               q.requested_usd, q.service_fee_usd, q.network_fee_usd,
               q.actual_network_fee_native, q.actual_network_fee_usd,
               q.actual_total_debit_usd, q.total_debit_usd, q.tx_hash,
               q.explorer_url, q.test_only, q.created_at,
               r.available_balance_usd, r.created_at AS receipt_created_at
        FROM gas_purchase_receipts r
        JOIN gas_purchase_quotes q ON q.id=r.quote_id
        WHERE r.token=$1 AND q.status='completed'
        """,
        str(token),
    )
    if not row:
        return None
    quote = dict(row)
    explorer = str(quote.get("explorer_url") or "").rstrip("/")
    tx_hash = str(quote.get("tx_hash") or "").strip()
    tx_url = ""
    if explorer and tx_hash:
        asset = str(quote.get("asset") or "").upper()
        if asset == "TON":
            tx_url = f"{explorer}/{tx_hash}"
        elif asset == "SOL":
            cluster = "devnet" if "devnet" in str(quote.get("network") or "").lower() else "mainnet-beta"
            suffix = f"?cluster={cluster}" if cluster != "mainnet-beta" else ""
            tx_url = f"{explorer}/tx/{tx_hash}{suffix}"
        else:
            tx_url = f"{explorer}/tx/{tx_hash}"
    return {
        "asset": str(quote["asset"]),
        "network": str(quote["network"]),
        "destination_address": str(quote["destination_address"]),
        "native_amount": str(quote["native_amount"]),
        "requested_usd": str(quote["requested_usd"]),
        "service_fee_usd": str(quote["service_fee_usd"]),
        "network_fee_usd": str(quote["actual_network_fee_usd"] if quote["actual_network_fee_usd"] is not None else quote["network_fee_usd"]),
        "actual_network_fee_native": str(quote["actual_network_fee_native"]) if quote["actual_network_fee_native"] is not None else None,
        "total_debited_usd": str(quote["actual_total_debit_usd"] if quote["actual_total_debit_usd"] is not None else quote["total_debit_usd"]),
        "available_balance_usd": str(quote["available_balance_usd"]),
        "tx_hash": tx_hash,
        "tx_url": tx_url,
        "test_only": bool(quote["test_only"]),
        "completed_at": quote["receipt_created_at"].isoformat(),
    }
