from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

from cryptography.fernet import Fernet
from eth_account import Account
from web3 import Web3
from web3.logs import DISCARD

from .config import get_settings
from .db import pool


TRANSFER_ABI = [{
    "anonymous": False,
    "inputs": [
        {"indexed": True, "name": "from", "type": "address"},
        {"indexed": True, "name": "to", "type": "address"},
        {"indexed": False, "name": "value", "type": "uint256"},
    ],
    "name": "Transfer",
    "type": "event",
}]

# Official canonical stablecoin contracts. RPC endpoints are configurable in Railway.
DEFAULT_METHODS = [
    {
        "code": "usdc_base", "display_name": "USDC · Base",
        "network_name": "Base", "chain_id": 8453,
        "rpc_url": "https://mainnet.base.org",
        "explorer_url": "https://basescan.org",
        "token_symbol": "USDC",
        "token_address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "token_decimals": 6,
    },
    {
        "code": "usdc_arbitrum", "display_name": "USDC · Arbitrum",
        "network_name": "Arbitrum One", "chain_id": 42161,
        "rpc_url": "https://arb1.arbitrum.io/rpc",
        "explorer_url": "https://arbiscan.io",
        "token_symbol": "USDC",
        "token_address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        "token_decimals": 6,
    },
    {
        "code": "usdc_ethereum", "display_name": "USDC · Ethereum",
        "network_name": "Ethereum", "chain_id": 1,
        "rpc_url": "https://ethereum-rpc.publicnode.com",
        "explorer_url": "https://etherscan.io",
        "token_symbol": "USDC",
        "token_address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        "token_decimals": 6,
    },
    {
        "code": "usdt_ethereum", "display_name": "USDT · Ethereum",
        "network_name": "Ethereum", "chain_id": 1,
        "rpc_url": "https://ethereum-rpc.publicnode.com",
        "explorer_url": "https://etherscan.io",
        "token_symbol": "USDT",
        "token_address": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
        "token_decimals": 6,
    },
]


class PaymentError(RuntimeError):
    pass


class PaymentService:
    """Noyra's EVM stablecoin checkout and verified-crediting service.

    This service deliberately does not sweep deposits or enable paid mode.
    Those operations require the separate treasury/gas-wallet stage and
    end-to-end operational tests.
    """

    def __init__(self) -> None:
        settings = get_settings()
        key = settings.WALLET_ENCRYPTION_KEY.strip()
        self.fernet = Fernet(key.encode()) if key else None
        self.credits_per_usd = max(1, int(settings.CREDITS_PER_USD))
        self.confirmations_required = 12

    def _require_encryption(self) -> Fernet:
        if self.fernet is None:
            raise PaymentError("Wallet encryption is not configured.")
        return self.fernet

    async def seed_default_methods(self) -> None:
        async with pool().acquire() as conn:
            async with conn.transaction():
                for method in DEFAULT_METHODS:
                    await conn.execute(
                        """
                        INSERT INTO payment_methods(
                            code,display_name,network_name,chain_id,rpc_url,
                            explorer_url,token_symbol,token_address,token_decimals,
                            enabled,is_custom
                        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,TRUE,FALSE)
                        ON CONFLICT(code) DO NOTHING
                        """,
                        method["code"], method["display_name"],
                        method["network_name"], method["chain_id"],
                        method["rpc_url"], method["explorer_url"],
                        method["token_symbol"], Web3.to_checksum_address(method["token_address"]),
                        method["token_decimals"],
                    )

    async def list_methods(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        rows = await pool().fetch(
            "SELECT * FROM payment_methods " +
            ("WHERE enabled=TRUE " if enabled_only else "") +
            "ORDER BY chain_id, token_symbol, id"
        )
        return [dict(row) for row in rows]

    async def add_custom_method(
        self, *, code: str, display_name: str, network_name: str,
        chain_id: int, rpc_url: str, explorer_url: str,
        token_symbol: str, token_address: str, token_decimals: int,
    ) -> int:
        if not (1 <= int(chain_id) <= 2**63 - 1):
            raise PaymentError("Invalid EVM chain ID.")
        if not (0 <= int(token_decimals) <= 36):
            raise PaymentError("Token decimals must be between 0 and 36.")
        if not rpc_url.startswith("https://"):
            raise PaymentError("RPC endpoint must use HTTPS.")
        if not explorer_url.startswith("https://"):
            raise PaymentError("Explorer URL must use HTTPS.")
        if not Web3.is_address(token_address):
            raise PaymentError("Invalid token contract address.")
        if not code.replace("_", "").isalnum():
            raise PaymentError("Method code may contain only letters, numbers and underscores.")
        row = await pool().fetchrow(
            """
            INSERT INTO payment_methods(
                code,display_name,network_name,chain_id,rpc_url,explorer_url,
                token_symbol,token_address,token_decimals,enabled,is_custom
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,TRUE,TRUE)
            RETURNING id
            """,
            code.lower(), display_name.strip(), network_name.strip(), int(chain_id),
            rpc_url.strip(), explorer_url.strip(), token_symbol.upper().strip(),
            Web3.to_checksum_address(token_address), int(token_decimals),
        )
        return int(row["id"])

    async def set_method_enabled(self, method_id: int, enabled: bool) -> bool:
        result = await pool().execute(
            "UPDATE payment_methods SET enabled=$2,updated_at=NOW() WHERE id=$1",
            int(method_id), bool(enabled),
        )
        return result.endswith("1")

    async def ensure_deposit_wallet(self, telegram_id: int) -> str:
        existing = await pool().fetchrow(
            "SELECT address FROM user_payment_wallets WHERE telegram_id=$1",
            int(telegram_id),
        )
        if existing:
            return str(existing["address"])
        fernet = self._require_encryption()
        account = Account.create()
        encrypted = fernet.encrypt(account.key.hex().encode()).decode()
        await pool().execute(
            """
            INSERT INTO user_payment_wallets(telegram_id,address,encrypted_private_key)
            VALUES($1,$2,$3) ON CONFLICT(telegram_id) DO NOTHING
            """,
            int(telegram_id), account.address, encrypted,
        )
        saved = await pool().fetchrow(
            "SELECT address FROM user_payment_wallets WHERE telegram_id=$1",
            int(telegram_id),
        )
        if not saved:
            raise PaymentError("Could not create a deposit wallet.")
        return str(saved["address"])

    async def create_intent(self, telegram_id: int, credits: int, method_id: int) -> dict[str, Any]:
        credits = int(credits)
        if credits < 1 or credits > 100_000_000:
            raise PaymentError("Choose a valid credit amount.")
        method = await pool().fetchrow(
            "SELECT * FROM payment_methods WHERE id=$1 AND enabled=TRUE",
            int(method_id),
        )
        if not method:
            raise PaymentError("That payment method is unavailable.")
        address = await self.ensure_deposit_wallet(telegram_id)
        amount_usd = Decimal(credits) / Decimal(self.credits_per_usd)
        quantum = Decimal(1).scaleb(-int(method["token_decimals"]))
        amount = amount_usd.quantize(quantum, rounding=ROUND_DOWN)
        if amount <= 0:
            raise PaymentError("The amount is below this token's precision.")
        intent_id = uuid.uuid4()
        row = await pool().fetchrow(
            """
            INSERT INTO payment_intents(
                id,telegram_id,payment_method_id,deposit_address,credits,
                expected_amount,token_symbol,token_decimals,expires_at
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,NOW()+INTERVAL '30 minutes')
            RETURNING *
            """,
            intent_id, int(telegram_id), int(method_id), address, credits,
            amount, method["token_symbol"], method["token_decimals"],
        )
        return {**dict(row), "method": dict(method)}

    async def _web3_for_method(self, method: dict[str, Any]) -> Web3:
        w3 = Web3(Web3.HTTPProvider(
            str(method["rpc_url"]),
            request_kwargs={"timeout": 25},
        ))
        connected = await asyncio.to_thread(w3.is_connected)
        if not connected:
            raise PaymentError(f"Could not connect to {method['network_name']} RPC.")
        chain_id = await asyncio.to_thread(lambda: w3.eth.chain_id)
        if int(chain_id) != int(method["chain_id"]):
            raise PaymentError("The RPC returned the wrong chain ID; payment was not credited.")
        return w3

    async def verify_and_credit(self, telegram_id: int, intent_id: str, tx_hash: str) -> dict[str, Any]:
        try:
            intent_uuid = uuid.UUID(str(intent_id))
            tx_hash = Web3.to_hex(hexstr=tx_hash.strip())
            if len(tx_hash) != 66:
                raise ValueError
        except Exception as exc:
            raise PaymentError("Invalid payment reference or transaction hash.") from exc

        async with pool().acquire() as conn:
            async with conn.transaction():
                intent = await conn.fetchrow(
                    """
                    SELECT pi.*,pm.chain_id,pm.rpc_url,pm.explorer_url,
                           pm.token_address,pm.token_symbol AS method_symbol
                    FROM payment_intents pi
                    JOIN payment_methods pm ON pm.id=pi.payment_method_id
                    WHERE pi.id=$1 AND pi.telegram_id=$2
                    FOR UPDATE OF pi
                    """,
                    intent_uuid, int(telegram_id),
                )
                if not intent:
                    raise PaymentError("Purchase request not found.")
                if intent["status"] in {"paid", "sweeping", "completed"}:
                    existing = await conn.fetchrow(
                        "SELECT tx_hash FROM payments WHERE intent_id=$1", intent_uuid
                    )
                    return {"already_paid": True, "tx_hash": existing["tx_hash"] if existing else None}
                if intent["status"] != "pending" or intent["expires_at"] <= datetime.now(timezone.utc):
                    raise PaymentError("This purchase request has expired. Create a new one.")
                duplicate = await conn.fetchrow("SELECT id FROM payments WHERE tx_hash=$1", tx_hash)
                if duplicate:
                    raise PaymentError("This transaction has already been used.")

                method = dict(intent)
                w3 = await self._web3_for_method(method)
                receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, tx_hash)
                if int(receipt.get("status", 0)) != 1:
                    raise PaymentError("The transaction failed on-chain.")
                latest_block = await asyncio.to_thread(lambda: w3.eth.block_number)
                confirmations = int(latest_block) - int(receipt["blockNumber"]) + 1
                if confirmations < self.confirmations_required:
                    raise PaymentError(
                        f"Not enough confirmations yet ({confirmations}/{self.confirmations_required})."
                    )

                contract = w3.eth.contract(
                    address=Web3.to_checksum_address(str(intent["token_address"])),
                    abi=TRANSFER_ABI,
                )
                events = await asyncio.to_thread(
                    lambda: contract.events.Transfer().process_receipt(receipt, errors=DISCARD)
                )
                expected_raw = int(
                    Decimal(str(intent["expected_amount"])) *
                    (Decimal(10) ** int(intent["token_decimals"]))
                )
                recipient = Web3.to_checksum_address(str(intent["deposit_address"]))
                matched = None
                for event in events:
                    args = event["args"]
                    # Do not accept a same-signature event emitted by a different contract.
                    if Web3.to_checksum_address(event["address"]) != Web3.to_checksum_address(str(intent["token_address"])):
                        continue
                    if (
                        Web3.to_checksum_address(args["to"]) == recipient
                        and int(args["value"]) >= expected_raw
                    ):
                        matched = event
                        break
                if matched is None:
                    raise PaymentError(
                        "No matching token transfer to this deposit wallet was found in that transaction."
                    )
                sender = Web3.to_checksum_address(matched["args"]["from"])
                paid_amount = Decimal(int(matched["args"]["value"])) / (
                    Decimal(10) ** int(intent["token_decimals"])
                )

                # Record payment and credit the ledger in one DB transaction.
                await conn.execute(
                    """
                    INSERT INTO payments(
                        intent_id,telegram_id,payment_method_id,tx_hash,
                        sender_address,recipient_address,amount,block_number,confirmations,status
                    ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,'sweep_pending')
                    """,
                    intent_uuid, int(telegram_id), int(intent["payment_method_id"]),
                    tx_hash, sender, recipient, paid_amount,
                    int(receipt["blockNumber"]), confirmations,
                )
                await conn.execute(
                    """
                    INSERT INTO credit_accounts(telegram_id,balance)
                    VALUES($1,$2)
                    ON CONFLICT(telegram_id) DO UPDATE
                    SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()
                    """,
                    int(telegram_id), int(intent["credits"]),
                )
                await conn.execute(
                    """
                    INSERT INTO credit_ledger(
                        telegram_id,amount,entry_type,reference,description,metadata
                    ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                    """,
                    int(telegram_id), int(intent["credits"]), f"payment:{tx_hash}",
                    f"Purchased {intent['credits']} Noyra credits",
                    json.dumps({
                        "intent_id": str(intent_uuid), "tx_hash": tx_hash,
                        "chain_id": int(intent["chain_id"]),
                        "token": str(intent["method_symbol"]),
                        "amount": str(paid_amount),
                    }),
                )
                await conn.execute(
                    "UPDATE payment_intents SET status='paid',updated_at=NOW() WHERE id=$1",
                    intent_uuid,
                )
                return {
                    "already_paid": False, "credits": int(intent["credits"]),
                    "amount": str(paid_amount), "symbol": str(intent["method_symbol"]),
                    "tx_hash": tx_hash, "explorer_url": str(intent["explorer_url"]),
                }


payment_service = PaymentService()
