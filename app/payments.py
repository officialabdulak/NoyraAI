from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from cryptography.fernet import Fernet, InvalidToken
from eth_account import Account
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from web3.logs import DISCARD

from .config import get_settings
from .db import pool
from .credit_pricing import credit_purchase_usd_per_credit
from .credit_pools import calculate_purchase_bonus
from .gas import GasError, gas_service, normalize_usd

logger = logging.getLogger(__name__)


# Shared ERC-20 ABI used by payment verification and sweep reconciliation.
# Keep both callable functions and the Transfer event in the same ABI.
TRANSFER_ABI = [
    {
        "inputs": [{"name": "owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "from", "type": "address"},
            {"indexed": True, "name": "to", "type": "address"},
            {"indexed": False, "name": "value", "type": "uint256"},
        ],
        "name": "Transfer",
        "type": "event",
    },
]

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
    {
        "code": "usdt_bnb", "display_name": "USDT · BNB",
        "network_name": "BNB Smart Chain", "chain_id": 56,
        "rpc_url": "https://bsc-dataseed.binance.org",
        "explorer_url": "https://bscscan.com",
        "token_symbol": "USDT",
        "token_address": "0x55d398326f99059fF775485246999027B3197955",
        "token_decimals": 18,
    },
    {
        "code": "usdc_bnb", "display_name": "USDC · BNB",
        "network_name": "BNB Smart Chain", "chain_id": 56,
        "rpc_url": "https://bsc-dataseed.binance.org",
        "explorer_url": "https://bscscan.com",
        "token_symbol": "USDC",
        "token_address": "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d",
        "token_decimals": 18,
    },
    {
        "code": "usdt_arbitrum", "display_name": "USDT0 · Arbitrum",
        "network_name": "Arbitrum One", "chain_id": 42161,
        "rpc_url": "https://arb1.arbitrum.io/rpc",
        "explorer_url": "https://arbiscan.io",
        "token_symbol": "USDT",
        "token_address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
        "token_decimals": 6,
    },
    {
        "code": "usdt_polygon", "display_name": "USDT · Polygon",
        "network_name": "Polygon PoS", "chain_id": 137,
        "rpc_url": "https://polygon-bor-rpc.publicnode.com",
        "explorer_url": "https://polygonscan.com",
        "token_symbol": "USDT",
        "token_address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        "token_decimals": 6,
    },
]


class PaymentError(RuntimeError):
    pass


def credits_for_deposit(amount: Decimal, credits_per_usd: int) -> int:
    """Convert a confirmed USD-pegged token deposit into whole credits, rounding down."""
    if credits_per_usd < 1 or amount <= 0:
        return 0
    return int((amount * Decimal(credits_per_usd)).to_integral_value(rounding=ROUND_DOWN))


def referral_commission_due(
    purchased_before: int,
    commission_credited_before: int,
    purchase_credits: int,
    commission_percent: int = 5,
) -> int:
    """Accumulate fractional commissions and pay each whole credit once earned."""
    cumulative_purchases = max(0, int(purchased_before)) + max(0, int(purchase_credits))
    earned_total = cumulative_purchases * max(0, int(commission_percent)) // 100
    return max(0, earned_total - max(0, int(commission_credited_before)))


class PaymentService:
    """Noyra's EVM stablecoin checkout and verified-crediting service.

    This service deliberately does not sweep deposits or enable paid mode.
    Those operations require the separate treasury/gas-wallet stage and
    end-to-end operational tests.
    """

    def __init__(self) -> None:
        self.settings = get_settings()
        self._gas_lock = asyncio.Lock()
        self.refresh_from_settings()

    def refresh_from_settings(self) -> None:
        settings = get_settings()
        self.settings = settings
        key = settings.WALLET_ENCRYPTION_KEY.strip()
        self.fernet = Fernet(key.encode()) if key else None
        self.credits_per_usd = max(1, int(settings.CREDITS_PER_USD))
        self.confirmations_required = max(1, int(settings.PAYMENT_CONFIRMATIONS))

    def _require_encryption(self) -> Fernet:
        if self.fernet is None:
            raise PaymentError("Wallet encryption is not configured.")
        return self.fernet

    def _decrypt_deposit_wallet_key(
        self, encrypted_value: str, expected_address: str
    ) -> tuple[str, bool]:
        """Decrypt a wallet key, optionally using a configured legacy recovery key.

        Returns (private_key, used_previous_key). Never logs key material.
        """
        current_fernet = self._require_encryption()
        used_previous_key = False
        try:
            private_key = current_fernet.decrypt(encrypted_value.encode()).decode()
        except InvalidToken:
            previous_key = str(
                getattr(self.settings, "WALLET_ENCRYPTION_KEY_PREVIOUS", "") or ""
            ).strip()
            if not previous_key:
                raise PaymentError(
                    "This wallet belongs to a legacy encryption key that is not configured. "
                    "No sweep was sent. If its original key is recovered, set it as "
                    "WALLET_ENCRYPTION_KEY_PREVIOUS and retry."
                ) from None
            try:
                previous_fernet = Fernet(previous_key.encode())
            except Exception:
                raise PaymentError(
                    "WALLET_ENCRYPTION_KEY_PREVIOUS is not a valid Fernet key. "
                    "The deposit wallet was left unchanged."
                ) from None
            try:
                private_key = previous_fernet.decrypt(encrypted_value.encode()).decode()
            except InvalidToken:
                raise PaymentError(
                    "Neither the current nor previous wallet encryption key can decrypt this deposit wallet. "
                    "The wallet record and funds were left unchanged; manual key recovery is required."
                ) from None
            used_previous_key = True

        try:
            account = Account.from_key(private_key)
        except Exception:
            raise PaymentError(
                "The decrypted deposit wallet key is invalid. The wallet record was left unchanged."
            ) from None
        if account.address.lower() != str(expected_address).lower():
            raise PaymentError(
                "Deposit wallet key/address mismatch; no key was changed and the sweep was aborted."
            )
        return private_key, used_previous_key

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
                        ON CONFLICT(code) DO UPDATE SET rpc_url=EXCLUDED.rpc_url,updated_at=NOW()
                        """,
                        method["code"], method["display_name"],
                        method["network_name"], method["chain_id"],
                        (self.settings.BASE_RPC_URL if method["code"] == "usdc_base" else
                         self.settings.ARBITRUM_RPC_URL if method["code"] == "usdc_arbitrum" else
                         self.settings.ETHEREUM_RPC_URL if method["code"] in {"usdc_ethereum", "usdt_ethereum"} else method["rpc_url"]),
                        method["explorer_url"],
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
        if token_symbol.upper().strip() not in {"USDC", "USDT", "DAI", "USDE", "FDUSD", "USDP", "PYUSD", "USD1"}:
            raise PaymentError("Custom methods must be USD-pegged stablecoins; volatile tokens need a price oracle first.")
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
        w3 = Web3(Web3.HTTPProvider(rpc_url.strip(), request_kwargs={"timeout": 20}))
        if not await asyncio.to_thread(w3.is_connected):
            raise PaymentError("Could not connect to the supplied RPC endpoint.")
        if int(await asyncio.to_thread(lambda: w3.eth.chain_id)) != int(chain_id):
            raise PaymentError("The supplied RPC endpoint does not match the chain ID.")
        token_contract = w3.eth.contract(
            address=Web3.to_checksum_address(token_address),
            abi=[
                {"inputs":[],"name":"decimals","outputs":[{"type":"uint8"}],"stateMutability":"view","type":"function"},
                {"inputs":[],"name":"symbol","outputs":[{"type":"string"}],"stateMutability":"view","type":"function"},
            ],
        )
        try:
            onchain_decimals, onchain_symbol = await asyncio.gather(
                asyncio.to_thread(token_contract.functions.decimals().call),
                asyncio.to_thread(token_contract.functions.symbol().call),
            )
        except Exception as exc:
            raise PaymentError("Could not read token symbol and decimals from that contract.") from exc
        if int(onchain_decimals) != int(token_decimals) or str(onchain_symbol).upper() != token_symbol.upper().strip():
            raise PaymentError("Token symbol/decimals do not match the contract on the selected chain.")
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

    async def remove_method(self, method_id: int) -> bool:
        used = await pool().fetchrow(
            "SELECT 1 FROM payment_intents WHERE payment_method_id=$1 LIMIT 1",
            int(method_id),
        )
        if used:
            raise PaymentError("This method has payment history; disable it instead of deleting it.")
        result = await pool().execute("DELETE FROM payment_methods WHERE id=$1", int(method_id))
        return result.endswith("1")

    async def audit_wallet_encryption(self) -> dict[str, Any]:
        """Read-only audit of every stored wallet ciphertext against its public address.

        The current permanent key is tested first. A configured legacy fallback is
        reported separately and is never used to rewrite or migrate a wallet.
        """
        current_fernet = self._require_encryption()
        current_key = str(self.settings.WALLET_ENCRYPTION_KEY or "").strip()
        previous_key = str(
            getattr(self.settings, "WALLET_ENCRYPTION_KEY_PREVIOUS", "") or ""
        ).strip()
        previous_fernet = None
        if previous_key:
            try:
                previous_fernet = Fernet(previous_key.encode())
            except Exception:
                previous_fernet = None

        report: dict[str, Any] = {
            "key_fingerprint": hashlib.sha256(current_key.encode("utf-8")).hexdigest(),
            "legacy_wallets": {"total": 0, "current_key_verified": 0, "previous_key_only": 0,
                               "undecryptable": 0, "address_mismatch": 0, "wallets": []},
            "generated_wallets": {"total": 0, "current_key_verified": 0, "previous_key_only": 0,
                                  "undecryptable": 0, "address_mismatch": 0, "wallets": []},
        }
        tables = (
            ("legacy_wallets", "user_payment_wallets"),
            ("generated_wallets", "user_payment_wallet_generations"),
        )
        for report_key, table_name in tables:
            rows = await pool().fetch(
                f"SELECT address, encrypted_private_key FROM {table_name} ORDER BY created_at"
            )
            section = report[report_key]
            section["total"] = len(rows)
            for row in rows:
                address = str(row["address"])
                encrypted_value = str(row["encrypted_private_key"])
                source = "current"
                private_key = None
                try:
                    private_key = current_fernet.decrypt(encrypted_value.encode()).decode()
                except InvalidToken:
                    source = "unavailable"
                    if previous_fernet is not None:
                        try:
                            private_key = previous_fernet.decrypt(encrypted_value.encode()).decode()
                            source = "previous"
                        except InvalidToken:
                            pass

                status = "undecryptable"
                if private_key is not None:
                    try:
                        derived_address = Account.from_key(private_key).address
                    except Exception:
                        status = "undecryptable"
                    else:
                        if derived_address.lower() != address.lower():
                            status = "address_mismatch"
                        elif source == "current":
                            status = "current_key_verified"
                        else:
                            status = "previous_key_only"
                section[status] += 1
                section["wallets"].append({
                    "address": address,
                    "status": status,
                    "key_source": source if private_key is not None else "none",
                })
        return report

    async def audit_sweep_receipts(self) -> dict[str, Any]:
        """Read-only verification of stored sweep hashes against chain receipts and token logs."""
        rows = await pool().fetch(
            """SELECT p.id AS payment_id,p.status AS payment_status,p.amount,p.sweep_tx_hash,
                      pi.deposit_address,pm.chain_id,pm.rpc_url,pm.network_name,
                      pm.token_address,pm.token_symbol,pm.token_decimals
               FROM payments p
               JOIN payment_intents pi ON pi.id=p.intent_id
               JOIN payment_methods pm ON pm.id=p.payment_method_id
               ORDER BY p.created_at,p.id"""
        )
        treasury = str(get_settings().TREASURY_ADDRESS or "").strip()
        treasury_valid = bool(treasury and Web3.is_address(treasury))
        treasury_address = Web3.to_checksum_address(treasury) if treasury_valid else None
        semaphore = asyncio.Semaphore(3)

        async def verify_row(row: Any) -> dict[str, Any]:
            item = {
                "payment_id": int(row["payment_id"]),
                "payment_status": str(row["payment_status"]),
                "sweep_tx_hash": str(row["sweep_tx_hash"] or ""),
                "chain_id": int(row["chain_id"]),
                "network": str(row["network_name"]),
                "deposit_address": str(row["deposit_address"]),
                "status": "missing_sweep_hash",
                "matching_transfer_raw": "0",
                "expected_transfer_raw": str(
                    int(Decimal(str(row["amount"])) * (Decimal(10) ** int(row["token_decimals"])))
                ),
            }
            if not item["sweep_tx_hash"]:
                return item
            if not treasury_valid:
                item["status"] = "treasury_unconfigured"
                return item
            try:
                async with semaphore:
                    method = dict(row)
                    w3 = await self._web3_for_method(method)
                    receipt = await asyncio.to_thread(
                        w3.eth.get_transaction_receipt, item["sweep_tx_hash"]
                    )
                    if int(receipt.get("status", 0)) != 1:
                        item["status"] = "failed_receipt"
                        return item
                    contract_address = Web3.to_checksum_address(str(row["token_address"]))
                    deposit_address = Web3.to_checksum_address(str(row["deposit_address"]))
                    contract = w3.eth.contract(address=contract_address, abi=TRANSFER_ABI)
                    events = await asyncio.to_thread(
                        lambda: contract.events.Transfer().process_receipt(receipt, errors=DISCARD)
                    )
                    matching_raw = sum(
                        int(event["args"]["value"])
                        for event in events
                        if Web3.to_checksum_address(event["address"]) == contract_address
                        and Web3.to_checksum_address(event["args"]["from"]) == deposit_address
                        and Web3.to_checksum_address(event["args"]["to"]) == treasury_address
                    )
                    item["matching_transfer_raw"] = str(matching_raw)
                    expected_raw = int(item["expected_transfer_raw"])
                    item["status"] = (
                        "verified" if matching_raw >= expected_raw
                        else "missing_matching_transfer"
                    )
            except Exception as exc:
                # Keep exception text out of the report; provider URLs can contain credentials.
                logger.warning(
                    "Read-only sweep receipt audit could not verify payment %s on chain %s (%s).",
                    item["payment_id"], item["chain_id"], type(exc).__name__,
                )
                item["status"] = "rpc_unavailable_or_unreadable"
            return item

        details = await asyncio.gather(*(verify_row(row) for row in rows))
        counts = {
            "total": len(details),
            "verified": sum(item["status"] == "verified" for item in details),
            "failed_receipt": sum(item["status"] == "failed_receipt" for item in details),
            "missing_matching_transfer": sum(item["status"] == "missing_matching_transfer" for item in details),
            "rpc_unavailable_or_unreadable": sum(item["status"] == "rpc_unavailable_or_unreadable" for item in details),
            "missing_sweep_hash": sum(item["status"] == "missing_sweep_hash" for item in details),
            "treasury_unconfigured": sum(item["status"] == "treasury_unconfigured" for item in details),
            "details": details,
        }
        return counts

    async def ensure_deposit_wallet(self, telegram_id: int) -> str:
        """Return the user's active new-generation wallet, creating it once if absent."""
        fernet = self._require_encryption()
        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(7812, hashtext($1::text))",
                    str(int(telegram_id)),
                )
                existing = await conn.fetchrow(
                    """SELECT address FROM user_payment_wallet_generations
                       WHERE telegram_id=$1 AND status='active'""",
                    int(telegram_id),
                )
                if existing:
                    return str(existing["address"])

                generation = await conn.fetchval(
                    """SELECT COALESCE(MAX(generation),0)+1
                       FROM user_payment_wallet_generations WHERE telegram_id=$1""",
                    int(telegram_id),
                )
                account = Account.create()
                encrypted = fernet.encrypt(account.key.hex().encode()).decode()
                saved = await conn.fetchrow(
                    """INSERT INTO user_payment_wallet_generations(
                           telegram_id,generation,address,encrypted_private_key,status
                       ) VALUES($1,$2,$3,$4,'active')
                       RETURNING address""",
                    int(telegram_id), int(generation), account.address, encrypted,
                )
                if not saved:
                    raise PaymentError("Could not create a deposit wallet.")
                return str(saved["address"])

    def validate_gas_wallet_private_key(self, private_key: str) -> str:
        """Validate an EVM hot-wallet key and return only its public address."""
        try:
            account = Account.from_key(str(private_key or "").strip())
        except Exception as exc:
            raise PaymentError("That EVM private key is invalid.") from exc
        return str(account.address)

    async def ensure_gas_deposit_wallet(self, telegram_id: int) -> str:
        """Create or return a dedicated Gas deposit wallet, separate from Credits wallets."""
        fernet = self._require_encryption()
        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(7813, hashtext($1::text))",
                    str(int(telegram_id)),
                )
                existing = await conn.fetchrow(
                    """SELECT address FROM gas_payment_wallet_generations
                       WHERE telegram_id=$1 AND status='active'""",
                    int(telegram_id),
                )
                if existing:
                    return str(existing["address"])
                generation = await conn.fetchval(
                    """SELECT COALESCE(MAX(generation),0)+1
                       FROM gas_payment_wallet_generations WHERE telegram_id=$1""",
                    int(telegram_id),
                )
                account = Account.create()
                encrypted = fernet.encrypt(account.key.hex().encode()).decode()
                saved = await conn.fetchrow(
                    """INSERT INTO gas_payment_wallet_generations(
                           telegram_id,generation,address,encrypted_private_key,status
                       ) VALUES($1,$2,$3,$4,'active') RETURNING address""",
                    int(telegram_id), int(generation), account.address, encrypted,
                )
                if not saved:
                    raise PaymentError("Could not create a Gas deposit wallet.")
                return str(saved["address"])

    async def get_intent(self, telegram_id: int, intent_id: str) -> dict[str, Any] | None:
        row = await pool().fetchrow(
            """
            SELECT pi.*, pm.network_name, pm.explorer_url, pm.token_symbol
            FROM payment_intents pi
            JOIN payment_methods pm ON pm.id=pi.payment_method_id
            WHERE pi.id=$1 AND pi.telegram_id=$2
            """,
            uuid.UUID(str(intent_id)), int(telegram_id),
        )
        return dict(row) if row else None

    async def get_active_intent(self, telegram_id: int, purpose: str = 'credits') -> dict[str, Any] | None:
        row = await pool().fetchrow(
            """
            SELECT pi.*, pm.network_name, pm.explorer_url, pm.token_symbol
            FROM payment_intents pi
            JOIN payment_methods pm ON pm.id=pi.payment_method_id
            WHERE pi.telegram_id=$1 AND pi.purpose=$2
              AND pi.status IN ('pending','verifying','sweeping')
              AND (pi.status='sweeping' OR pi.checkout_active=TRUE)
            ORDER BY pi.updated_at DESC, pi.created_at DESC
            LIMIT 1
            """,
            int(telegram_id), str(purpose),
        )
        return dict(row) if row else None

    async def cancel_intent(self, telegram_id: int, intent_id: str) -> dict[str, Any]:
        """Cancel an unpaid checkout only when its deposit token balance is zero."""
        try:
            intent_uuid = uuid.UUID(str(intent_id))
        except (TypeError, ValueError) as exc:
            raise PaymentError("This payment order is invalid.") from exc

        async with pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT pi.*, pm.chain_id, pm.rpc_url, pm.token_address,
                              pm.token_symbol AS method_symbol
                       FROM payment_intents pi
                       JOIN payment_methods pm ON pm.id=pi.payment_method_id
                       WHERE pi.id=$1 AND pi.telegram_id=$2
                       FOR UPDATE OF pi""",
                    intent_uuid, int(telegram_id),
                )
                if not row:
                    raise PaymentError("That payment order could not be found.")
                if str(row["status"]) != "pending":
                    if str(row["status"]) in {"verifying", "sweeping"}:
                        raise PaymentError(
                            "This payment is already being processed, so it cannot be cancelled safely."
                        )
                    raise PaymentError("This order is no longer active.")

                method = dict(row)
                w3 = await self._web3_for_method(method)
                recipient = Web3.to_checksum_address(str(row["deposit_address"]))
                token_address = Web3.to_checksum_address(str(row["token_address"]))
                token = w3.eth.contract(
                    address=token_address,
                    abi=[{
                        "inputs": [{"name": "account", "type": "address"}],
                        "name": "balanceOf",
                        "outputs": [{"name": "", "type": "uint256"}],
                        "stateMutability": "view",
                        "type": "function",
                    }],
                )
                balance_raw = int(await asyncio.to_thread(
                    token.functions.balanceOf(recipient).call
                ))
                if balance_raw > 0:
                    raise PaymentError(
                        f"Funds are already present in your deposit wallet ({row['method_symbol']}). "
                        "Noyra cannot cancel this order safely. Please use I Paid or contact Support."
                    )

                existing_payment = await conn.fetchrow(
                    "SELECT id FROM payments WHERE intent_id=$1",
                    intent_uuid,
                )
                if existing_payment:
                    raise PaymentError(
                        "A payment record already exists for this order. Contact Support before cancelling."
                    )

                cancelled = await conn.fetchrow(
                    """UPDATE payment_intents
                       SET checkout_active=FALSE,updated_at=NOW()
                       WHERE id=$1 AND telegram_id=$2 AND status='pending'
                         AND checkout_active=TRUE
                       RETURNING id, credits, purpose, plan_id""",
                    intent_uuid, int(telegram_id),
                )
                if not cancelled:
                    raise PaymentError("The order changed while cancelling. Refresh your checkout.")
                return {
                    "id": str(cancelled["id"]),
                    "credits": int(cancelled["credits"]),
                    "purpose": str(cancelled.get("purpose") or "credits"),
                    "plan_id": cancelled.get("plan_id"),
                }

    async def cancel_all_pending_intents(self, telegram_id: int) -> dict[str, int]:
        """Close all active checkout slots while keeping every old order verifiable."""
        async with pool().acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    """SELECT id,status FROM payment_intents
                       WHERE telegram_id=$1
                         AND status IN ('pending','verifying','sweeping')
                         AND checkout_active=TRUE
                       ORDER BY created_at
                       FOR UPDATE""",
                    int(telegram_id),
                )
                cancelled = 0
                processing = 0
                for row in rows:
                    if str(row["status"]) in {"verifying", "sweeping"}:
                        processing += 1
                        continue
                    updated = await conn.fetchrow(
                        """UPDATE payment_intents
                           SET checkout_active=FALSE,updated_at=NOW()
                           WHERE id=$1 AND telegram_id=$2 AND status='pending'
                             AND checkout_active=TRUE
                           RETURNING id""",
                        row["id"], int(telegram_id),
                    )
                    if updated:
                        cancelled += 1
        return {
            "cancelled": cancelled,
            "funds_detected": 0,
            "processing": processing,
            "payment_records": 0,
        }

    async def clear_alt_test_order_once(self) -> dict[str, Any]:
        """Sacrifice the explicitly approved legacy 0.5 USDT alt-account test order."""
        order_id = uuid.UUID("5089b0b3-4a81-4bf8-9a71-b700b172b522")
        telegram_id = 8312794716
        async with pool().acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchrow(
                    """INSERT INTO crypto_test_order_cleanup_state(
                           reset_key,order_id,telegram_id
                       ) VALUES('alt_test_usdt_05_v1',$1,$2)
                       ON CONFLICT(reset_key) DO NOTHING
                       RETURNING reset_key""",
                    order_id, telegram_id,
                )
                if not inserted:
                    state = await conn.fetchrow(
                        """SELECT completed_at FROM crypto_test_order_cleanup_state
                           WHERE reset_key='alt_test_usdt_05_v1'"""
                    )
                    return {"already_done": True, "completed": bool(state and state["completed_at"])}
                row = await conn.fetchrow(
                    """SELECT id,telegram_id,expected_amount,token_symbol,status
                       FROM payment_intents
                       WHERE id=$1 FOR UPDATE""",
                    order_id,
                )
                if (
                    not row
                    or int(row["telegram_id"] or 0) != telegram_id
                    or Decimal(str(row["expected_amount"])) != Decimal("0.5")
                    or str(row["token_symbol"]).upper() != "USDT"
                    or str(row["status"]) != "sweeping"
                ):
                    raise PaymentError(
                        "The identified alt-account 0.5 USDT test order no longer matches the approved cleanup target; no order was changed."
                    )
                await conn.execute(
                    """UPDATE payment_intents
                       SET status='expired',checkout_active=FALSE,updated_at=NOW()
                       WHERE id=$1 AND telegram_id=$2""",
                    order_id, telegram_id,
                )
                await conn.execute(
                    """INSERT INTO crypto_test_order_cleanup_user_notices(telegram_id)
                       VALUES($1) ON CONFLICT(telegram_id) DO NOTHING""",
                    telegram_id,
                )
                await conn.execute(
                    """UPDATE crypto_test_order_cleanup_state
                       SET completed_at=NOW() WHERE reset_key='alt_test_usdt_05_v1'"""
                )
                return {"already_done": False, "completed": True, "cancelled": 1}

    async def reset_legacy_checkout_sessions(self) -> dict[str, int | bool]:
        """One-time global reset: hide old checkout sessions without expiring orders."""
        async with pool().acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchrow(
                    """INSERT INTO crypto_wallet_checkout_reset_state(
                           reset_key,completed_at,deactivated_orders,processing_orders,unlinked_orders
                       ) VALUES('wallet_generation_reset_v1',NOW(),0,0,0)
                       ON CONFLICT(reset_key) DO NOTHING
                       RETURNING reset_key"""
                )
                if not inserted:
                    state = await conn.fetchrow(
                        """SELECT deactivated_orders,processing_orders,unlinked_orders
                           FROM crypto_wallet_checkout_reset_state
                           WHERE reset_key='wallet_generation_reset_v1'"""
                    )
                    return {
                        "already_done": True,
                        "deactivated": int(state["deactivated_orders"]) if state else 0,
                        "processing": int(state["processing_orders"]) if state else 0,
                        "unlinked": int(state["unlinked_orders"]) if state else 0,
                    }

                rows = await conn.fetch(
                    """SELECT id,telegram_id,status
                       FROM payment_intents
                       WHERE checkout_active=TRUE
                         AND status IN ('pending','verifying','sweeping')
                       ORDER BY created_at
                       FOR UPDATE"""
                )
                user_ids = sorted({
                    int(row["telegram_id"]) for row in rows
                    if row["telegram_id"] is not None
                })
                if user_ids:
                    await conn.executemany(
                        """INSERT INTO crypto_wallet_reset_user_notices(telegram_id)
                           VALUES($1) ON CONFLICT(telegram_id) DO NOTHING""",
                        [(user_id,) for user_id in user_ids],
                    )

                deactivated = 0
                processing = 0
                unlinked = 0
                for row in rows:
                    if str(row["status"]) in {"verifying", "sweeping"}:
                        processing += 1
                        continue
                    updated = await conn.fetchrow(
                        """UPDATE payment_intents
                           SET checkout_active=FALSE,updated_at=NOW()
                           WHERE id=$1 AND status='pending' AND checkout_active=TRUE
                           RETURNING id""",
                        row["id"],
                    )
                    if not updated:
                        continue
                    if row["telegram_id"] is None:
                        unlinked += 1
                    else:
                        deactivated += 1

                await conn.execute(
                    """UPDATE crypto_wallet_checkout_reset_state
                       SET completed_at=NOW(),deactivated_orders=$1,
                           processing_orders=$2,unlinked_orders=$3
                       WHERE reset_key='wallet_generation_reset_v1'""",
                    deactivated, processing, unlinked,
                )
                return {
                    "already_done": False,
                    "deactivated": deactivated,
                    "processing": processing,
                    "unlinked": unlinked,
                    "users": len(user_ids),
                }

    async def change_intent_method(
        self, telegram_id: int, intent_id: str, method_id: int
    ) -> dict[str, Any]:
        """Switch checkout methods, reusing an already-processing destination order."""
        intent_uuid = uuid.UUID(str(intent_id))
        async with pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT * FROM payment_intents
                       WHERE id=$1 AND telegram_id=$2
                       FOR UPDATE""",
                    intent_uuid, int(telegram_id),
                )
                if not row:
                    raise PaymentError("That payment order could not be found.")

                method = await conn.fetchrow(
                    "SELECT * FROM payment_methods WHERE id=$1 AND enabled=TRUE",
                    int(method_id),
                )
                if not method:
                    raise PaymentError("That payment method is unavailable.")

                if int(row["payment_method_id"]) == int(method_id):
                    selected = await conn.fetchrow(
                        """SELECT pi.*, pm.network_name, pm.explorer_url,
                                  pm.token_symbol, pm.id AS selected_method_id
                           FROM payment_intents pi
                           JOIN payment_methods pm ON pm.id=pi.payment_method_id
                           WHERE pi.id=$1""",
                        intent_uuid,
                    )
                    updated = dict(selected)
                    method = dict(method)
                else:
                    # If this method already has a payment being verified or
                    # swept, move the user's checkout view to that exact order.
                    # Never cancel, rewrite, or duplicate an in-flight payment.
                    existing = await conn.fetchrow(
                        """SELECT pi.*, pm.network_name, pm.explorer_url,
                                  pm.token_symbol
                           FROM payment_intents pi
                           JOIN payment_methods pm ON pm.id=pi.payment_method_id
                           WHERE pi.telegram_id=$1 AND pi.payment_method_id=$2
                             AND pi.purpose=$3 AND pi.status IN ('verifying','sweeping')
                           ORDER BY pi.updated_at DESC, pi.created_at DESC
                           LIMIT 1
                           FOR UPDATE OF pi""",
                        int(telegram_id), int(method_id), str(row["purpose"] or "credits"),
                    )
                    if existing:
                        updated = dict(existing)
                        method = await conn.fetchrow(
                            "SELECT * FROM payment_methods WHERE id=$1",
                            int(method_id),
                        )
                    else:
                        # Only an unpaid pending order can be rewritten.
                        # A verifying/sweeping current order must finish rather
                        # than being silently detached from its payment.
                        if str(row["status"]) != "pending" or row["expires_at"] <= datetime.now(timezone.utc):
                            raise PaymentError(
                                "Your current payment is already processing. "
                                "It will remain active until confirmation finishes."
                            )

                        pending_destination = await conn.fetchrow(
                            """SELECT * FROM payment_intents
                               WHERE telegram_id=$1 AND payment_method_id=$2
                                 AND purpose=$3 AND status='pending'
                               ORDER BY created_at DESC
                               LIMIT 1
                               FOR UPDATE""",
                            int(telegram_id), int(method_id), str(row["purpose"] or "credits"),
                        )
                        if pending_destination:
                            await conn.execute(
                                """UPDATE payment_intents
                                   SET status='expired',updated_at=NOW()
                                   WHERE id=$1 AND status='pending'""",
                                uuid.UUID(str(pending_destination["id"])),
                            )

                        locked_unit_price = row["credit_price_usd"]
                        amount_usd = (
                            Decimal(str(locked_unit_price)) * Decimal(int(row["credits"]))
                            if locked_unit_price is not None
                            else Decimal(int(row["credits"])) / Decimal(int(row["credits_per_usd"] or self.credits_per_usd))
                        )
                        quantum = Decimal(1).scaleb(-int(method["token_decimals"]))
                        amount = amount_usd.quantize(quantum, rounding=ROUND_DOWN)
                        if amount <= 0:
                            raise PaymentError("The amount is below this token's precision.")
                        updated_row = await conn.fetchrow(
                            """UPDATE payment_intents
                               SET payment_method_id=$3, token_symbol=$4,
                                   token_decimals=$5, expected_amount=$6,
                                   updated_at=NOW()
                               WHERE id=$1 AND telegram_id=$2 AND status='pending'
                               RETURNING *""",
                            intent_uuid, int(telegram_id), int(method_id),
                            method["token_symbol"], method["token_decimals"], amount,
                        )
                        if not updated_row:
                            raise PaymentError("The order changed while switching networks. Please reopen it.")
                        updated = dict(updated_row)

        return {
            **updated,
            "method": dict(method),
            "network_name": str(method["network_name"]),
            "token_symbol": str(method["token_symbol"]),
            "explorer_url": str(method["explorer_url"]),
            "display_amount": format(Decimal(str(updated["expected_amount"])).normalize(), "f"),
        }

    async def release_expired_empty_checkouts(self, telegram_id: int | None = None) -> dict[str, int]:
        """Release expired checkout slots only after confirming their address is empty."""
        rows = await pool().fetch(
            """SELECT pi.id,pi.deposit_address,pm.chain_id,pm.rpc_url,pm.token_address,pm.network_name
               FROM payment_intents pi
               JOIN payment_methods pm ON pm.id=pi.payment_method_id
               WHERE ($1::bigint IS NULL OR pi.telegram_id=$1)
                 AND pi.status='pending'
                 AND pi.checkout_active=TRUE AND pi.expires_at<=NOW()
                 AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.intent_id=pi.id)
               ORDER BY pi.created_at LIMIT 3""",
            int(telegram_id) if telegram_id is not None else None,
        )
        released = 0
        funded = 0
        unresolved = 0
        for row in rows:
            try:
                method = dict(row)
                w3 = await self._web3_for_method(method)
                token = w3.eth.contract(
                    address=Web3.to_checksum_address(str(row["token_address"])),
                    abi=[{
                        "inputs": [{"name": "account", "type": "address"}],
                        "name": "balanceOf",
                        "outputs": [{"type": "uint256"}],
                        "stateMutability": "view",
                        "type": "function",
                    }],
                )
                balance = int(await asyncio.to_thread(
                    token.functions.balanceOf(
                        Web3.to_checksum_address(str(row["deposit_address"]))
                    ).call
                ))
            except Exception:
                unresolved += 1
                logger.warning(
                    "Could not verify an expired crypto checkout; it remains active for safety."
                )
                continue

            if balance > 0:
                funded += 1
                continue

            result = await pool().execute(
                """UPDATE payment_intents SET checkout_active=FALSE,updated_at=NOW()
                   WHERE id=$1 AND status='pending' AND checkout_active=TRUE
                     AND expires_at<=NOW()
                     AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.intent_id=$1)""",
                row["id"],
            )
            if result.endswith("1"):
                released += 1

        return {"released": released, "funded": funded, "unresolved": unresolved}

    async def create_intent(
        self, telegram_id: int, credits: int, method_id: int, *,
        purpose: str = "credits", plan_id: str | None = None,
    ) -> dict[str, Any]:
        credits = int(credits)
        purpose = str(purpose or "credits").strip().lower()
        if purpose not in {"credits", "subscription"}:
            raise PaymentError("Invalid payment purpose.")
        if purpose == "subscription" and not str(plan_id or "").strip():
            raise PaymentError("A subscription plan is required for this checkout.")
        if purpose == "credits" and plan_id is not None:
            raise PaymentError("Credit checkouts cannot include a subscription plan.")
        if credits < 1 or credits > 100_000_000:
            raise PaymentError("Choose a valid credit amount.")
        method = await pool().fetchrow(
            "SELECT * FROM payment_methods WHERE id=$1 AND enabled=TRUE",
            int(method_id),
        )
        if not method:
            raise PaymentError("That payment method is unavailable.")

        # An expired address is released only after an on-chain zero-balance check.
        # Funded or RPC-unreachable checkouts stay verifiable and keep their slot.
        await self.release_expired_empty_checkouts(telegram_id)
        active = await pool().fetchrow(
            """SELECT id FROM payment_intents
               WHERE telegram_id=$1 AND purpose IN ('credits','subscription')
                 AND status IN ('pending','verifying') AND checkout_active=TRUE
               LIMIT 1""",
            int(telegram_id),
        )
        if active:
            raise PaymentError(
                "You already have an active crypto checkout. Verify that order before opening another one."
            )

        address = await self.ensure_deposit_wallet(telegram_id)
        credit_purchase_whitelisted = False
        credit_price_usd = None
        if purpose == "credits":
            special_price = await credit_purchase_usd_per_credit(int(telegram_id))
            credit_purchase_whitelisted = special_price is not None
            credit_price_usd = special_price or (Decimal(1) / Decimal(self.credits_per_usd))
            amount_usd = Decimal(credits) * credit_price_usd
        else:
            amount_usd = Decimal(credits) / Decimal(self.credits_per_usd)
        quantum = Decimal(1).scaleb(-int(method["token_decimals"]))
        amount = amount_usd.quantize(quantum, rounding=ROUND_DOWN)
        if amount <= 0:
            raise PaymentError("The amount is below this token's precision.")
        intent_id = uuid.uuid4()
        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(7812, hashtext($1::text))",
                    str(int(telegram_id)),
                )
                active = await conn.fetchrow(
                    """SELECT id FROM payment_intents
                       WHERE telegram_id=$1 AND purpose IN ('credits','subscription')
                         AND status IN ('pending','verifying') AND checkout_active=TRUE
                       LIMIT 1""",
                    int(telegram_id),
                )
                if active:
                    raise PaymentError(
                        "You already have an active crypto checkout. Verify that order before opening another one."
                    )
                row = await conn.fetchrow(
                    """
                    INSERT INTO payment_intents(
                        id,telegram_id,payment_method_id,deposit_address,credits,
                        expected_amount,token_symbol,token_decimals,credits_per_usd,expires_at,
                        purpose,plan_id,credit_price_usd,credit_purchase_whitelisted
                    ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,NOW()+INTERVAL '30 minutes',$10,$11,$12,$13)
                    RETURNING *
                    """,
                    intent_id, int(telegram_id), int(method_id), address, credits,
                    amount, method["token_symbol"], method["token_decimals"], self.credits_per_usd,
                    purpose, str(plan_id) if plan_id is not None else None,
                    credit_price_usd, credit_purchase_whitelisted,
                )
        return {**dict(row), "method": dict(method), "display_amount": format(amount.normalize(), "f")}

    async def create_gas_intent(
        self, telegram_id: int, amount_usd: Decimal | int | str, method_id: int
    ) -> dict[str, Any]:
        """Create a USD Gas crypto checkout using the live Credits Crypto Pay method list."""
        usd_amount = normalize_usd(amount_usd)
        if usd_amount > Decimal("100000000"):
            raise PaymentError("The maximum Gas crypto deposit is $100,000,000.")
        method = await pool().fetchrow(
            "SELECT * FROM payment_methods WHERE id=$1 AND enabled=TRUE",
            int(method_id),
        )
        if not method:
            raise PaymentError("That crypto payment method is unavailable.")
        await self.release_expired_empty_checkouts(telegram_id)
        active = await pool().fetchrow(
            """SELECT id FROM payment_intents
               WHERE telegram_id=$1 AND purpose='gas'
                 AND status IN ('pending','verifying','sweeping') LIMIT 1""",
            int(telegram_id),
        )
        if active:
            raise PaymentError("You already have an active Gas Crypto Deposit. Finish or close it first.")
        address = await self.ensure_gas_deposit_wallet(telegram_id)
        method_data = dict(method)
        w3 = await self._web3_for_method(method_data)
        scan_from_block = int(await asyncio.to_thread(lambda: w3.eth.block_number))
        deposit_address = Web3.to_checksum_address(str(address))
        token_address = Web3.to_checksum_address(str(method["token_address"]))
        balance_contract = w3.eth.contract(
            address=token_address,
            abi=[{
                "inputs": [{"name": "account", "type": "address"}],
                "name": "balanceOf",
                "outputs": [{"name": "", "type": "uint256"}],
                "stateMutability": "view",
                "type": "function",
            }],
        )
        existing_balance = int(await asyncio.to_thread(
            lambda: balance_contract.functions.balanceOf(deposit_address).call(
                block_identifier=scan_from_block
            )
        ))
        if existing_balance > 0:
            previous_sweep = await pool().fetchrow(
                """SELECT p.block_number
                   FROM payments p
                   JOIN payment_intents pi ON pi.id=p.intent_id
                   WHERE pi.purpose='gas' AND p.recipient_address=$1 AND p.status='swept'
                   ORDER BY p.created_at DESC LIMIT 1""",
                deposit_address,
            )
            if not previous_sweep or int(previous_sweep["block_number"] or 0) <= 0:
                raise PaymentError(
                    "This Gas deposit wallet has an unreconciled balance without a safe confirmation checkpoint. "
                    "Contact support before creating another checkout."
                )
            scan_from_block = int(previous_sweep["block_number"]) + 1
        quantum = Decimal(1).scaleb(-int(method["token_decimals"]))
        expected_amount = usd_amount.quantize(quantum, rounding=ROUND_DOWN)
        if expected_amount <= 0:
            raise PaymentError("The USD amount is below this token's precision.")
        intent_id = uuid.uuid4()
        async with pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(7813, hashtext($1::text))",
                    str(int(telegram_id)),
                )
                active = await conn.fetchrow(
                    """SELECT id FROM payment_intents
                       WHERE telegram_id=$1 AND purpose='gas'
                         AND status IN ('pending','verifying','sweeping') LIMIT 1""",
                    int(telegram_id),
                )
                if active:
                    raise PaymentError("You already have an active Gas Crypto Deposit. Finish or close it first.")
                row = await conn.fetchrow(
                    """INSERT INTO payment_intents(
                           id,telegram_id,payment_method_id,deposit_address,credits,
                           expected_amount,token_symbol,token_decimals,credits_per_usd,
                           expires_at,purpose,gas_amount_usd,checkout_active
                       ) VALUES($1,$2,$3,$4,1,$5,$6,$7,1000,NOW()+INTERVAL '30 minutes','gas',$8,FALSE)
                       RETURNING *""",
                    intent_id, int(telegram_id), int(method_id), address,
                    expected_amount, method["token_symbol"], method["token_decimals"], usd_amount,
                )
        return {
            **dict(row), "method": dict(method),
            "display_amount": format(expected_amount.normalize(), "f"),
            "display_usd": format(usd_amount.normalize(), "f"),
        }

    async def create_subscription_intent(self, telegram_id: int, plan_id: str, method_id: int) -> dict[str, Any]:
        plan = await pool().fetchrow(
            "SELECT * FROM subscription_plans WHERE id=$1 AND active=TRUE",
            str(plan_id),
        )
        if not plan or bool(plan["is_custom"]):
            raise PaymentError("That subscription plan is not available for online checkout.")
        allowed_plan_ids = {"standard_1m", "standard_3m", "standard_6m"}
        if str(plan_id) not in allowed_plan_ids:
            raise PaymentError("That subscription plan is not available for this account.")
        amount_credits = int(Decimal(str(plan["price_usd"])) * Decimal(self.credits_per_usd))
        intent = await self.create_intent(
            telegram_id, amount_credits, method_id,
            purpose="subscription", plan_id=str(plan_id),
        )
        intent["purpose"] = "subscription"
        intent["plan_id"] = str(plan_id)
        intent["plan_name"] = str(plan["name"])
        intent["price_usd"] = str(plan["price_usd"])
        intent["duration_days"] = int(plan["duration_days"])
        return intent

    async def _web3_for_method(self, method: dict[str, Any]) -> Web3:
        w3 = Web3(Web3.HTTPProvider(
            str(method["rpc_url"]),
            request_kwargs={"timeout": 25},
        ))
        # BNB Smart Chain uses PoA-style block headers with an extended
        # extraData field. Normalize that field before any block reads
        # (fee estimation, receipts, reconciliation, and sweep retries).
        if int(method["chain_id"]) == 56:
            w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        connected = await asyncio.to_thread(w3.is_connected)
        if not connected:
            raise PaymentError(f"Could not connect to {method['network_name']} RPC.")
        chain_id = await asyncio.to_thread(lambda: w3.eth.chain_id)
        if int(chain_id) != int(method["chain_id"]):
            raise PaymentError("The RPC returned the wrong chain ID; payment was not credited.")
        return w3

    async def _gas_deposit_confirmation_state(
        self,
        intent: dict[str, Any],
        method: dict[str, Any],
        deposit: str,
        token: str,
        w3: Web3,
        latest_block: int,
    ) -> dict[str, int]:
        """Sum only incoming token transfers with the chain's required confirmations."""
        start_block = int(intent.get("gas_scan_from_block") or 0)
        if start_block <= 0 or start_block > int(latest_block):
            raise PaymentError("Gas deposit confirmation metadata is missing or invalid.")
        required_by_chain = {
            1: 12,
            56: 15,
            8453: 5,
            42161: 5,
            137: 128,
        }
        required = int(required_by_chain.get(int(method["chain_id"]), 12))
        if int(latest_block) - start_block > 100000:
            raise PaymentError(
                "This Gas deposit is outside the automatic confirmation scan window. "
                "The balance remains untouched and needs support reconciliation."
            )
        transfer_topic = Web3.to_hex(Web3.keccak(text="Transfer(address,address,uint256)"))
        recipient_topic = Web3.to_hex(bytes.fromhex(deposit[2:]).rjust(32, b"\x00"))
        total_raw = 0
        confirmed_raw = 0
        pending_raw = 0
        minimum_pending_confirmations: int | None = None
        chunk_size = 2000
        for chunk_start in range(start_block, int(latest_block) + 1, chunk_size):
            chunk_end = min(int(latest_block), chunk_start + chunk_size - 1)
            try:
                logs = await asyncio.to_thread(
                    w3.eth.get_logs,
                    {
                        "fromBlock": chunk_start,
                        "toBlock": chunk_end,
                        "address": token,
                        "topics": [transfer_topic, None, recipient_topic],
                    },
                )
            except Exception as exc:
                raise PaymentError(
                    f"Could not verify Gas deposit confirmations on {method['network_name']}: {exc}"
                ) from exc
            for log in logs:
                if str(log.get("address") or "").lower() != token.lower():
                    continue
                value = int.from_bytes(bytes(log["data"]), "big")
                block_number = int(log["blockNumber"])
                confirmations = int(latest_block) - block_number + 1
                total_raw += value
                if confirmations >= required:
                    confirmed_raw += value
                else:
                    pending_raw += value
                    minimum_pending_confirmations = (
                        confirmations if minimum_pending_confirmations is None
                        else min(minimum_pending_confirmations, confirmations)
                    )
        return {
            "total_raw": total_raw,
            "confirmed_raw": confirmed_raw,
            "pending_raw": pending_raw,
            "required_confirmations": required,
            "current_confirmations": int(minimum_pending_confirmations or required),
        }

    async def _fee_fields(self, w3: Web3) -> dict[str, int]:
        latest = await asyncio.to_thread(w3.eth.get_block, "latest")
        base_fee = latest.get("baseFeePerGas")
        if base_fee is not None:
            try:
                priority = await asyncio.to_thread(lambda: w3.eth.max_priority_fee)
            except Exception:
                priority = w3.to_wei(0.001, "gwei")
            return {"type": 2, "maxFeePerGas": int(base_fee) * 2 + int(priority),
                    "maxPriorityFeePerGas": int(priority)}
        price = await asyncio.to_thread(lambda: w3.eth.gas_price)
        return {"gasPrice": int(Decimal(price) * Decimal("1.20"))}

    async def _send_native_gas(self, w3: Web3, target: str, amount: int, chain_id: int) -> str:
        settings = get_settings()
        if not settings.GAS_WALLET_PRIVATE_KEY.strip():
            raise PaymentError("Gas wallet is not configured. Payment is recorded for admin recovery.")
        gas_account = Account.from_key(settings.GAS_WALLET_PRIVATE_KEY.strip())
        fee_fields = await self._fee_fields(w3)
        async with self._gas_lock:
            nonce = await asyncio.to_thread(w3.eth.get_transaction_count, gas_account.address, "pending")
            draft = {"from": gas_account.address, "to": target, "value": int(amount),
                     "nonce": nonce, "chainId": int(chain_id), **fee_fields}
            gas_limit = await asyncio.to_thread(w3.eth.estimate_gas, draft)
            tx = {**draft, "gas": max(21000, int(Decimal(gas_limit) * Decimal("1.20")))}
            required = int(amount) + int(tx["gas"]) * int(
                tx.get("maxFeePerGas", tx.get("gasPrice", 0))
            )
            balance = await asyncio.to_thread(w3.eth.get_balance, gas_account.address)
            if balance < required:
                raise PaymentError("Gas wallet has insufficient native balance for funding and fees.")
            signed = gas_account.sign_transaction(tx)
            tx_hash = await asyncio.to_thread(w3.eth.send_raw_transaction, signed.raw_transaction)
        receipt = await asyncio.to_thread(w3.eth.wait_for_transaction_receipt, tx_hash, 180)
        if int(receipt.get("status", 0)) != 1:
            raise PaymentError("Gas top-up transaction failed on-chain.")
        return tx_hash.hex()

    async def _sweep_deposit(self, intent: dict[str, Any], method: dict[str, Any], payment_id: int) -> tuple[str, str | None]:
        settings = get_settings()
        if not settings.TREASURY_ADDRESS.strip():
            raise PaymentError("Treasury address is not configured. Payment remains pending sweep.")
        if not settings.GAS_WALLET_PRIVATE_KEY.strip():
            raise PaymentError("Gas wallet is not configured. Payment remains pending sweep.")
        w3 = await self._web3_for_method(method)
        deposit = Web3.to_checksum_address(str(intent["deposit_address"]))
        treasury = Web3.to_checksum_address(settings.TREASURY_ADDRESS.strip())
        token_address = Web3.to_checksum_address(str(method["token_address"]))
        contract = w3.eth.contract(address=token_address, abi=[
            {"inputs":[{"name":"owner","type":"address"}],"name":"balanceOf","outputs":[{"type":"uint256"}],"stateMutability":"view","type":"function"},
            {"inputs":[{"name":"to","type":"address"},{"name":"value","type":"uint256"}],"name":"transfer","outputs":[{"type":"bool"}],"stateMutability":"nonpayable","type":"function"},
            {
                "anonymous": False,
                "inputs": [
                    {"indexed": True, "name": "from", "type": "address"},
                    {"indexed": True, "name": "to", "type": "address"},
                    {"indexed": False, "name": "value", "type": "uint256"},
                ],
                "name": "Transfer",
                "type": "event",
            },
        ])
        wallet_balance = int(await asyncio.to_thread(contract.functions.balanceOf(deposit).call))
        if wallet_balance <= 0:
            raise PaymentError("Deposit wallet has no token balance to sweep.")
        if str(intent.get("purpose") or "credits") == "gas":
            payment_amount = await pool().fetchval(
                "SELECT amount FROM payments WHERE id=$1 AND status='sweeping'",
                int(payment_id),
            )
            if payment_amount is None:
                raise PaymentError("Gas payment amount is missing; sweep was not started.")
            amount = int(
                Decimal(str(payment_amount)) * (Decimal(10) ** int(intent["token_decimals"]))
            )
            if wallet_balance < amount:
                raise PaymentError(
                    "The confirmed Gas deposit balance changed before the sweep. "
                    "Check again so the new balance can be re-verified."
                )
        else:
            amount = wallet_balance
        encrypted = await pool().fetchrow(
            """SELECT encrypted_private_key
               FROM gas_payment_wallet_generations WHERE address=$1 AND $2='gas'
               UNION ALL
               SELECT encrypted_private_key
               FROM user_payment_wallet_generations WHERE address=$1 AND $2<>'gas'
               UNION ALL
               SELECT encrypted_private_key
               FROM user_payment_wallets WHERE address=$1 AND $2<>'gas'
               LIMIT 1""",
            deposit, str(intent.get("purpose") or "credits"),
        )
        if not encrypted:
            raise PaymentError("Encrypted deposit wallet key is missing.")
        encrypted_value = str(encrypted["encrypted_private_key"])
        private_key, used_previous_key = self._decrypt_deposit_wallet_key(
            encrypted_value, deposit
        )
        deposit_account = Account.from_key(private_key)
        if used_previous_key:
            # Re-encrypt only after the legacy key decrypted successfully and the
            # derived address matched the user's recorded deposit address.
            rotated_value = self._require_encryption().encrypt(private_key.encode()).decode()
            if str(intent.get("purpose") or "credits") == "gas":
                await pool().execute(
                    """UPDATE gas_payment_wallet_generations
                       SET encrypted_private_key=$1
                       WHERE address=$2 AND encrypted_private_key=$3""",
                    rotated_value, deposit, encrypted_value,
                )
            else:
                await pool().execute(
                    """UPDATE user_payment_wallet_generations
                       SET encrypted_private_key=$1
                       WHERE address=$2 AND encrypted_private_key=$3""",
                    rotated_value, deposit, encrypted_value,
                )
                await pool().execute(
                    """UPDATE user_payment_wallets
                       SET encrypted_private_key=$1
                       WHERE address=$2 AND encrypted_private_key=$3""",
                    rotated_value, deposit, encrypted_value,
                )

        fee_fields = await self._fee_fields(w3)
        transfer = contract.functions.transfer(treasury, int(amount))
        base = {"from": deposit, "chainId": int(method["chain_id"]), **fee_fields}
        max_fee = int(fee_fields.get("maxFeePerGas", fee_fields.get("gasPrice", 0)))
        if max_fee <= 0:
            raise PaymentError("Could not determine a valid network gas price for the token sweep.")

        # Some RPC nodes reject eth_estimateGas when the token-holding wallet has
        # zero native coin, even though the gas wallet is ready to fund it.
        # Provision a conservative gas buffer first, then estimate accurately.
        gas_tx_hash = None
        native_balance = await asyncio.to_thread(w3.eth.get_balance, deposit)
        estimate_buffer = 150000 * max_fee
        if int(native_balance) < estimate_buffer:
            gas_tx_hash = await self._send_native_gas(
                w3, deposit,
                int(estimate_buffer - native_balance + estimate_buffer // 5),
                int(method["chain_id"]),
            )
            native_balance = await asyncio.to_thread(w3.eth.get_balance, deposit)

        try:
            estimate = await asyncio.to_thread(transfer.estimate_gas, base)
            gas_limit = max(50000, int(Decimal(estimate) * Decimal("1.30")))
        except Exception as exc:
            raise PaymentError(f"Could not safely estimate token sweep gas after gas funding: {exc}") from exc

        needed = gas_limit * max_fee
        if int(native_balance) < needed:
            extra_gas_hash = await self._send_native_gas(
                w3, deposit, int(needed - native_balance + needed // 5), int(method["chain_id"])
            )
            gas_tx_hash = extra_gas_hash or gas_tx_hash
        nonce = await asyncio.to_thread(w3.eth.get_transaction_count, deposit, "pending")
        tx = await asyncio.to_thread(
            transfer.build_transaction,
            {**base, "nonce": nonce, "gas": gas_limit},
        )
        signed = deposit_account.sign_transaction(tx)
        tx_hash = await asyncio.to_thread(w3.eth.send_raw_transaction, signed.raw_transaction)
        await pool().execute(
            "UPDATE payments SET sweep_tx_hash=$2,updated_at=NOW() WHERE id=$1 AND status='sweeping'",
            int(payment_id), tx_hash.hex(),
        )
        receipt = await asyncio.to_thread(w3.eth.wait_for_transaction_receipt, tx_hash, 240)
        if int(receipt.get("status", 0)) != 1:
            raise PaymentError("Token sweep failed on-chain.")
        deposit_after = await asyncio.to_thread(contract.functions.balanceOf(deposit).call)
        sweep_events = await asyncio.to_thread(
            lambda: contract.events.Transfer().process_receipt(receipt, errors=DISCARD)
        )
        swept_raw = sum(
            int(event["args"]["value"]) for event in sweep_events
            if Web3.to_checksum_address(event["address"]) == token_address
            and Web3.to_checksum_address(event["args"]["from"]) == deposit
            and Web3.to_checksum_address(event["args"]["to"]) == treasury
        )
        if str(intent.get("purpose") or "credits") == "gas":
            if swept_raw != int(amount):
                raise PaymentError("Gas Treasury sweep amount does not match the confirmed payment amount.")
        elif int(deposit_after) != 0 or swept_raw < int(amount):
            raise PaymentError("Sweep receipt succeeded but token transfer reconciliation failed; manual review required.")
        return tx_hash.hex(), gas_tx_hash

    async def _credit_verified_payment(self, conn, intent: dict[str, Any], tx_hash: str,
                                        amount: Decimal, credits: int, chain_id: int, symbol: str) -> dict[str, Any] | None:
        if str(intent.get("purpose") or "credits") == "gas":
            payment = await conn.fetchrow(
                """SELECT id,status,sweep_tx_hash FROM payments
                   WHERE intent_id=$1 FOR UPDATE""",
                intent["id"],
            )
            if not payment or str(payment["status"]) != "swept" or not payment["sweep_tx_hash"]:
                raise PaymentError("Gas balance cannot be credited before the Treasury sweep succeeds.")
            try:
                balance = await gas_service.credit_crypto_after_sweep(conn, int(payment["id"]))
            except GasError as exc:
                raise PaymentError(str(exc)) from exc
            return {"gas_balance_usd": str(balance)}
        if str(intent.get("purpose") or "credits") == "subscription":
            payment = await conn.fetchrow("SELECT id FROM payments WHERE intent_id=$1", intent["id"])
            plan = await conn.fetchrow(
                "SELECT * FROM subscription_plans WHERE id=$1 AND active=TRUE",
                str(intent.get("plan_id") or ""),
            )
            if not payment or not plan:
                raise PaymentError("Subscription payment is verified, but its plan could not be loaded. Contact support.")
            claimed = await conn.fetchrow(
                "SELECT subscription_id FROM subscription_payment_events WHERE payment_id=$1",
                int(payment["id"]),
            )
            if claimed:
                return
            current = await conn.fetchrow(
                """SELECT id,expires_at,daily_allowance,
                          pending_daily_allowance,pending_daily_allowance_date
                   FROM user_subscriptions
                   WHERE telegram_id=$1 AND status='active' AND expires_at>NOW()
                   ORDER BY expires_at DESC LIMIT 1 FOR UPDATE""",
                int(intent["telegram_id"]),
            )
            allowance = int(plan["daily_allowance"])
            pending_allowance = None
            pending_allowance_date = None
            if current and allowance == 400:
                allowance = int(current["daily_allowance"])
                pending_allowance = current["pending_daily_allowance"]
                pending_allowance_date = current["pending_daily_allowance_date"]
                if pending_allowance is not None and pending_allowance_date <= datetime.now(timezone.utc).date():
                    allowance = int(pending_allowance)
                    pending_allowance = None
                    pending_allowance_date = None
                if allowance == 500 and pending_allowance is None:
                    pending_allowance = 400
                    pending_allowance_date = datetime.now(timezone.utc).date() + timedelta(days=1)
            starts = current["expires_at"] if current else datetime.now(timezone.utc)
            expires = starts + timedelta(days=int(plan["duration_days"]))
            if current:
                await conn.execute("UPDATE user_subscriptions SET status='expired' WHERE id=$1", int(current["id"]))
            subscription = await conn.fetchrow(
                """INSERT INTO user_subscriptions(
                    telegram_id,plan_id,plan_name,duration_days,price_usd,daily_allowance,
                    starts_at,expires_at,payment_id,
                    pending_daily_allowance,pending_daily_allowance_date
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) RETURNING id""",
                int(intent["telegram_id"]), str(plan["id"]), str(plan["name"]),
                int(plan["duration_days"]), Decimal(str(plan["price_usd"])),
                allowance, starts, expires, int(payment["id"]),
                pending_allowance, pending_allowance_date,
            )
            await conn.execute(
                """INSERT INTO subscription_payment_events(payment_id,subscription_id,tx_hash)
                   VALUES($1,$2,$3) ON CONFLICT DO NOTHING""",
                int(payment["id"]), int(subscription["id"]), str(tx_hash),
            )
            if not current:
                await conn.execute(
                    """INSERT INTO daily_credit_allowances(telegram_id,allowance_date,remaining)
                       VALUES($1,(NOW() AT TIME ZONE 'UTC')::date,$2)
                       ON CONFLICT(telegram_id) DO UPDATE SET
                         allowance_date=EXCLUDED.allowance_date,remaining=EXCLUDED.remaining,updated_at=NOW()""",
                    int(intent["telegram_id"]), allowance,
                )
            return
        # Credit-ledger idempotency applies to credit purchases only. A prior
        # credit entry must never prevent a separately purchased subscription
        # from being activated.
        existing = await conn.fetchrow(
            "SELECT id FROM credit_ledger WHERE reference=$1", f"payment:{tx_hash}"
        )
        if existing:
            return
        payment_credit = await conn.fetchrow(
            """
            INSERT INTO credit_ledger(
                telegram_id,amount,entry_type,reference,description,metadata
            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
            ON CONFLICT(reference) DO NOTHING RETURNING id
            """,
            int(intent["telegram_id"]), int(credits), f"payment:{tx_hash}",
            f"Purchased {credits} Noyra credits",
            json.dumps({"intent_id": str(intent["id"]), "tx_hash": tx_hash,
                        "chain_id": chain_id, "token": symbol, "amount": str(amount),
                        "credit_purchase_whitelisted": bool(intent.get("credit_purchase_whitelisted", False))}),
        )
        commission_notice = None
        if payment_credit:
            await conn.execute(
                """
                INSERT INTO credit_accounts(
                    telegram_id,balance,purchased_balance,giftable_balance
                )
                VALUES($1,$2::BIGINT,$2::BIGINT,CASE WHEN $3 THEN 0::BIGINT ELSE $2::BIGINT END)
                ON CONFLICT(telegram_id) DO UPDATE
                SET balance=credit_accounts.balance+EXCLUDED.balance,
                    purchased_balance=credit_accounts.purchased_balance+EXCLUDED.purchased_balance,
                    giftable_balance=credit_accounts.giftable_balance+EXCLUDED.giftable_balance,
                    updated_at=NOW()
                """,
                int(intent["telegram_id"]), int(credits),
                bool(intent.get("credit_purchase_whitelisted", False)),
            )
            # Campaign bonus is G•C: reply-only, never P•C or giftable.
            campaign_active = await conn.fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM bot_settings
                     WHERE key='credit_purchase_bonus_50_started_at'
                       AND NOW() < value::timestamptz + INTERVAL '72 hours'
                   )"""
            )
            if campaign_active:
                bonus = calculate_purchase_bonus(int(credits), 50)
                if bonus > 0:
                    bonus_entry = await conn.fetchrow(
                        """
                        INSERT INTO credit_ledger(
                            telegram_id,amount,entry_type,reference,description,metadata
                        ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                        ON CONFLICT(reference) DO NOTHING RETURNING id
                        """,
                        int(intent["telegram_id"]), bonus,
                        f"credit-purchase-bonus-50:payment:{tx_hash}",
                        f"3-day 50% purchased-credit bonus ({credits} purchased; reply-only)",
                        json.dumps({"source":"credit_purchase_bonus_50_reply_only",
                                    "campaign":"credit_purchase_bonus_50","percent":50,
                                    "purchase_credits":int(credits),"payment_tx_hash":tx_hash,
                                    "reply_only":True}),
                    )
                    if bonus_entry:
                        await conn.execute(
                            """
                            INSERT INTO credit_accounts(telegram_id,balance)
                            VALUES($1,$2)
                            ON CONFLICT(telegram_id) DO UPDATE
                            SET balance=credit_accounts.balance+EXCLUDED.balance,
                                updated_at=NOW()
                            """,
                            int(intent["telegram_id"]), bonus,
                        )
            referral = await conn.fetchrow(
                "SELECT referred_by FROM user_onboarding WHERE telegram_id=$1",
                int(intent["telegram_id"]),
            )
            referrer_id = int(referral["referred_by"]) if referral and referral["referred_by"] else None
            if referrer_id:
                referred_id = int(intent["telegram_id"])
                await conn.execute(
                    """
                    INSERT INTO referral_commission_state(
                        referrer_telegram_id,referred_telegram_id,commission_percent
                    )
                    SELECT $1,$2,
                           CASE WHEN ua.role='super_admin' THEN 0
                                WHEN ua.role='admin' OR EXISTS(
                                    SELECT 1 FROM reply_admins ra
                                    WHERE ra.telegram_id=ua.telegram_id AND ra.active=TRUE
                                ) THEN 5
                                ELSE 5 END
                    FROM user_accounts ua WHERE ua.telegram_id=$1
                    ON CONFLICT(referred_telegram_id) DO NOTHING
                    """,
                    referrer_id, referred_id,
                )
                commission_state = await conn.fetchrow(
                    """
                    SELECT purchased_credits,credited_commission,commission_percent
                    FROM referral_commission_state
                    WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                    FOR UPDATE
                    """,
                    referrer_id, referred_id,
                )
                if commission_state:
                    commission = referral_commission_due(
                        int(commission_state["purchased_credits"]),
                        int(commission_state["credited_commission"]),
                        int(credits),
                        int(commission_state["commission_percent"]),
                    )
                    new_purchased_total = int(commission_state["purchased_credits"]) + int(credits)
                    new_commission_total = int(commission_state["credited_commission"]) + commission
                    await conn.execute(
                        """
                        UPDATE referral_commission_state
                        SET purchased_credits=$3,credited_commission=$4,updated_at=NOW()
                        WHERE referrer_telegram_id=$1 AND referred_telegram_id=$2
                        """,
                        referrer_id, referred_id, new_purchased_total, new_commission_total,
                    )
                    if commission > 0:
                        referral_credit = await conn.fetchrow(
                            """
                            INSERT INTO credit_ledger(
                                telegram_id,amount,entry_type,reference,description,metadata
                            ) VALUES($1,$2,'credit',$3,$4,$5::jsonb)
                            ON CONFLICT(reference) DO NOTHING RETURNING id
                            """,
                            referrer_id, commission, f"referral-purchase:{tx_hash}",
                            f"{int(commission_state['commission_percent'])}% referral commission from {int(credits)} purchased credits",
                            json.dumps({
                                "referred_user_id": referred_id,
                                "purchase_credits": int(credits),
                                "cumulative_purchase_credits": new_purchased_total,
                                "commission_percent": int(commission_state["commission_percent"]),
                                "payment_tx_hash": tx_hash,
                            }),
                        )
                        if referral_credit:
                            await conn.execute(
                                """
                                INSERT INTO credit_accounts(telegram_id,balance)
                                VALUES($1,$2)
                                ON CONFLICT(telegram_id) DO UPDATE
                                SET balance=credit_accounts.balance+EXCLUDED.balance,updated_at=NOW()
                                """,
                                referrer_id, commission,
                            )
                            await conn.execute(
                                """INSERT INTO referral_commission_notification_deliveries(
                                       reference,referrer_telegram_id,referred_telegram_id,
                                       commission,commission_percent
                                   ) VALUES($1,$2,$3,$4,$5)
                                   ON CONFLICT(reference) DO NOTHING""",
                                f"referral-purchase:{tx_hash}", referrer_id, referred_id,
                                commission, int(commission_state["commission_percent"]),
                            )
                            commission_notice = {
                                "referrer_telegram_id": referrer_id,
                                "commission": commission,
                                "percent": int(commission_state["commission_percent"]),
                                "referred_telegram_id": referred_id,
                            }
        return commission_notice

    async def check_payment(self, telegram_id: int, intent_id: str) -> dict[str, Any]:
        """Confirm checkout from the live token balance; never scan block ranges.

        Each user has a dedicated deposit wallet. The full on-chain token balance
        is the payment evidence, including funds received before checkout opened.
        The intent lock and unique internal reference prevent the same balance
        from being credited twice while the deposit is swept to treasury.
        """
        try:
            intent_uuid = uuid.UUID(str(intent_id))
        except (TypeError, ValueError) as exc:
            raise PaymentError("This payment request is invalid.") from exc

        intent_row = await pool().fetchrow(
            """
            SELECT pi.*,pm.chain_id,pm.rpc_url,pm.explorer_url,pm.token_address,
                   pm.token_symbol AS method_symbol
            FROM payment_intents pi
            JOIN payment_methods pm ON pm.id=pi.payment_method_id
            WHERE pi.id=$1 AND pi.telegram_id=$2
            """,
            intent_uuid, int(telegram_id),
        )
        if not intent_row:
            raise PaymentError("Payment request not found.")
        intent = dict(intent_row)

        if intent["status"] in {"completed", "paid"}:
            paid = await pool().fetchrow(
                "SELECT credited_credits,amount FROM payments WHERE intent_id=$1",
                intent_uuid,
            )
            purpose = str(intent.get("purpose") or "credits")
            gas_balance = None
            if purpose == "gas":
                gas_balance = await pool().fetchval(
                    "SELECT balance_usd FROM gas_accounts WHERE telegram_id=$1",
                    int(telegram_id),
                )
            return {
                "already_paid": True,
                "found": purpose == "gas",
                "credits": int((paid["credited_credits"] if paid else 0) or intent["credits"]),
                "amount": str(paid["amount"]) if paid else str(intent["expected_amount"]),
                "purpose": purpose,
                "gas_balance_usd": str(gas_balance) if gas_balance is not None else None,
                "plan_id": intent.get("plan_id"),
            }
        if intent["status"] == "sweeping":
            if str(intent.get("purpose") or "credits") == "gas":
                payment = await pool().fetchrow(
                    "SELECT * FROM payments WHERE intent_id=$1",
                    intent_uuid,
                )
                should_retry = bool(payment and str(payment["status"]) == "sweep_failed")
                if payment and str(payment["status"]) == "sweeping":
                    stale = await pool().fetchrow(
                        """UPDATE payments SET status='sweep_failed',updated_at=NOW()
                           WHERE id=$1 AND status='sweeping'
                             AND updated_at < NOW()-INTERVAL '10 minutes'
                           RETURNING id""",
                        int(payment["id"]),
                    )
                    should_retry = bool(stale)
                if payment and should_retry:
                    payment_data = dict(payment)
                    if not payment_data.get("sweep_tx_hash"):
                        method = dict(intent)
                        w3 = await self._web3_for_method(method)
                        recipient = Web3.to_checksum_address(str(intent["deposit_address"]))
                        token = Web3.to_checksum_address(str(intent["token_address"]))
                        token_contract = w3.eth.contract(address=token, abi=TRANSFER_ABI)
                        latest_block = int(await asyncio.to_thread(lambda: w3.eth.block_number))
                        wallet_balance_raw = int(await asyncio.to_thread(
                            lambda: token_contract.functions.balanceOf(recipient).call(
                                block_identifier=latest_block
                            )
                        ))
                        confirmation = await self._gas_deposit_confirmation_state(
                            intent, method, recipient, token, w3, latest_block
                        )
                        if int(confirmation["total_raw"]) != wallet_balance_raw:
                            raise PaymentError(
                                "The Gas deposit balance changed during sweep recovery and could not be reconciled. "
                                "No additional USD Gas was credited."
                            )
                        if int(confirmation["pending_raw"]) > 0:
                            await pool().execute(
                                "UPDATE payments SET updated_at=NOW() WHERE id=$1 AND status='sweep_failed'",
                                int(payment_data["id"]),
                            )
                            decimals = int(intent["token_decimals"])
                            return {
                                "found": False,
                                "pending_confirmations": True,
                                "confirmed_amount": str(Decimal(int(confirmation["confirmed_raw"])) / (Decimal(10) ** decimals)),
                                "pending_amount": str(Decimal(int(confirmation["pending_raw"])) / (Decimal(10) ** decimals)),
                                "wallet_balance": str(Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)),
                                "required_amount": str(intent["expected_amount"]),
                                "symbol": str(intent["method_symbol"]),
                                "current_confirmations": int(confirmation["current_confirmations"]),
                                "required_confirmations": int(confirmation["required_confirmations"]),
                                "purpose": "gas",
                            }
                        decimals = int(intent["token_decimals"])
                        if wallet_balance_raw < int(
                            Decimal(str(intent["expected_amount"])) * (Decimal(10) ** decimals)
                        ):
                            await pool().execute(
                                "UPDATE payments SET updated_at=NOW() WHERE id=$1 AND status='sweep_failed'",
                                int(payment_data["id"]),
                            )
                            return {
                                "found": False,
                                "insufficient_balance": True,
                                "wallet_balance": str(Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)),
                                "required_amount": str(intent["expected_amount"]),
                                "symbol": str(intent["method_symbol"]),
                                "purpose": "gas",
                            }
                        refreshed_amount = Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)
                        if refreshed_amount < Decimal(str(payment_data["amount"])):
                            raise PaymentError(
                                "The Gas deposit balance is lower than the previously verified amount. Manual review is required."
                            )
                        await pool().execute(
                            """UPDATE payments SET amount=$2,block_number=$3,confirmations=$4,updated_at=NOW()
                               WHERE id=$1 AND status='sweep_failed' AND sweep_tx_hash IS NULL""",
                            int(payment_data["id"]), refreshed_amount, latest_block,
                            int(confirmation["required_confirmations"]),
                        )
                        payment_data["amount"] = refreshed_amount
                    recovered = await self.retry_sweep(int(payment_data["id"]))
                    if str(recovered.get("purpose") or "") == "gas":
                        balance = await gas_service.get_balance(int(telegram_id))
                        return {
                            "found": True,
                            "already_paid": False,
                            "purpose": "gas",
                            "amount": str(recovered.get("amount") or payment_data["amount"]),
                            "symbol": str(intent["method_symbol"]),
                            "tx_hash": str(payment_data["tx_hash"]),
                            "sweep_tx_hash": str(recovered["sweep_tx_hash"]),
                            "gas_tx_hash": recovered.get("gas_tx_hash"),
                            "gas_balance_usd": str(balance),
                            "explorer_url": str(intent["explorer_url"]),
                        }
            raise PaymentError("Your payment has already been detected and is being processed. Please check again shortly.")
        if intent["status"] != "pending":
            raise PaymentError("This payment request is no longer active. Contact support if you already sent the funds.")

        # Read the actual USDT0/USDC balance at the deposit address. There is
        # deliberately no eth_blockNumber, get_logs, or historical block scan.
        method = dict(intent)
        w3 = await self._web3_for_method(method)
        recipient = Web3.to_checksum_address(str(intent["deposit_address"]))
        token = Web3.to_checksum_address(str(intent["token_address"]))
        token_contract = w3.eth.contract(
            address=token,
            abi=[{
                "inputs": [{"name": "account", "type": "address"}],
                "name": "balanceOf",
                "outputs": [{"name": "", "type": "uint256"}],
                "stateMutability": "view",
                "type": "function",
            }],
        )
        purpose = str(intent.get("purpose") or "credits")
        latest_block = None
        if purpose == "gas":
            latest_block = int(await asyncio.to_thread(lambda: w3.eth.block_number))
            wallet_balance_raw = int(await asyncio.to_thread(
                lambda: token_contract.functions.balanceOf(recipient).call(
                    block_identifier=latest_block
                )
            ))
        else:
            wallet_balance_raw = int(await asyncio.to_thread(
                token_contract.functions.balanceOf(recipient).call
            ))
        decimals = int(intent["token_decimals"])
        expected_raw = int(
            Decimal(str(intent["expected_amount"])) * (Decimal(10) ** decimals)
        )
        if purpose == "gas":
            confirmation = await self._gas_deposit_confirmation_state(
                intent, method, recipient, token, w3, int(latest_block)
            )
            if int(confirmation["total_raw"]) != wallet_balance_raw:
                if wallet_balance_raw == 0 and int(confirmation["total_raw"]) == 0:
                    return {
                        "found": False,
                        "credits": int(intent["credits"]),
                        "wallet_balance": "0",
                        "required_amount": str(intent["expected_amount"]),
                        "symbol": str(intent["method_symbol"]),
                        "insufficient_balance": True,
                        "purpose": "gas",
                    }
                raise PaymentError(
                    "The Gas deposit wallet balance does not match verified incoming token transfers. "
                    "No sweep or USD Gas credit was made."
                )
            if int(confirmation["pending_raw"]) > 0:
                confirmed_amount = Decimal(int(confirmation["confirmed_raw"])) / (Decimal(10) ** decimals)
                pending_amount = Decimal(int(confirmation["pending_raw"])) / (Decimal(10) ** decimals)
                return {
                    "found": False,
                    "pending_confirmations": True,
                    "confirmed_amount": str(confirmed_amount),
                    "pending_amount": str(pending_amount),
                    "wallet_balance": str(Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)),
                    "required_amount": str(intent["expected_amount"]),
                    "symbol": str(intent["method_symbol"]),
                    "current_confirmations": int(confirmation["current_confirmations"]),
                    "required_confirmations": int(confirmation["required_confirmations"]),
                    "purpose": "gas",
                }
        if wallet_balance_raw < expected_raw:
            wallet_balance = Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)
            return {
                "found": False,
                "credits": int(intent["credits"]),
                "wallet_balance": str(wallet_balance),
                "required_amount": str(intent["expected_amount"]),
                "symbol": str(intent["method_symbol"]),
                "insufficient_balance": True,
                "purpose": purpose,
            }

        paid_amount = Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)
        credited_credits = credits_for_deposit(
            paid_amount, int(intent["credits_per_usd"])
        )
        payment_block_number = int(latest_block) if purpose == "gas" else 0
        payment_confirmations = int(confirmation["required_confirmations"]) if purpose == "gas" else 0
        if credited_credits < int(intent["credits"]):
            raise PaymentError("The deposit wallet balance is below the requested credit value.")

        # Claim this intent before sweeping. The unique synthetic reference is
        # internal evidence, not a fabricated blockchain transaction hash.
        balance_reference = f"balance-check:{intent_uuid}"
        async with pool().acquire() as conn:
            async with conn.transaction():
                locked = await conn.fetchrow(
                    "SELECT status FROM payment_intents WHERE id=$1 FOR UPDATE",
                    intent_uuid,
                )
                if not locked or locked["status"] != "pending":
                    raise PaymentError("This payment is already being processed. Please check again shortly.")
                duplicate = await conn.fetchrow(
                    "SELECT id FROM payments WHERE tx_hash=$1",
                    balance_reference,
                )
                if duplicate:
                    raise PaymentError("This wallet balance has already been assigned to a payment.")
                # Use the fresh balance read immediately before claiming this
                # intent; do not perform network I/O while holding a DB lock.
                paid_amount = Decimal(wallet_balance_raw) / (Decimal(10) ** decimals)
                credited_credits = credits_for_deposit(
                    paid_amount, int(intent["credits_per_usd"])
                )
                payment_row = await conn.fetchrow(
                    """
                    INSERT INTO payments(
                        intent_id,telegram_id,payment_method_id,tx_hash,
                        sender_address,recipient_address,amount,block_number,
                        confirmations,credited_credits,status
                    )
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'sweeping')
                    RETURNING id
                    """,
                    intent_uuid, int(telegram_id), int(intent["payment_method_id"]),
                    balance_reference, "BALANCE_VERIFIED", recipient,
                    paid_amount, payment_block_number, payment_confirmations, credited_credits,
                )
                await conn.execute(
                    "UPDATE payment_intents SET status='sweeping',checkout_active=FALSE,updated_at=NOW() WHERE id=$1",
                    intent_uuid,
                )

        try:
            sweep_hash, gas_hash = await self._sweep_deposit(
                intent, method, int(payment_row["id"])
            )
            async with pool().acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE payments SET status='swept',sweep_tx_hash=$2,updated_at=NOW() WHERE intent_id=$1",
                        intent_uuid, sweep_hash,
                    )
                    await conn.execute(
                        "UPDATE payment_intents SET status='completed',checkout_active=FALSE,updated_at=NOW() WHERE id=$1",
                        intent_uuid,
                    )
                    commission_notice = await self._credit_verified_payment(
                        conn, intent, balance_reference, paid_amount,
                        credited_credits, int(intent["chain_id"]),
                        str(intent["method_symbol"]),
                    )
            return {
                "found": True,
                "already_paid": False,
                "credits": credited_credits,
                "requested_credits": int(intent["credits"]),
                "amount": str(paid_amount),
                "purpose": str(intent.get("purpose") or "credits"),
                "plan_id": intent.get("plan_id"),
                "referral_commission": commission_notice,
                "gas_balance_usd": (
                    commission_notice.get("gas_balance_usd")
                    if str(intent.get("purpose") or "credits") == "gas" and commission_notice
                    else None
                ),
                "symbol": str(intent["method_symbol"]),
                "tx_hash": None,
                "balance_verified": True,
                "sweep_tx_hash": sweep_hash,
                "gas_tx_hash": gas_hash,
                "explorer_url": str(intent["explorer_url"]),
            }
        except Exception as exc:
            async with pool().acquire() as conn:
                async with conn.transaction():
                    current = await conn.fetchrow(
                        "SELECT status FROM payment_intents WHERE id=$1 FOR UPDATE",
                        intent_uuid,
                    )
                    if current and current["status"] == "sweeping":
                        await conn.execute(
                            "UPDATE payments SET status='sweep_failed',updated_at=NOW() WHERE intent_id=$1",
                            intent_uuid,
                        )
            if isinstance(exc, PaymentError):
                raise
            raise PaymentError(
                f"Balance was verified, but the deposit sweep needs attention: {exc}"
            ) from exc

    async def verify_and_credit(self, telegram_id: int, intent_id: str, tx_hash: str) -> dict[str, Any]:
        try:
            intent_uuid = uuid.UUID(str(intent_id))
            tx_hash = Web3.to_hex(hexstr=tx_hash.strip())
            if len(tx_hash) != 66:
                raise ValueError
        except Exception as exc:
            raise PaymentError("Invalid payment reference or transaction hash.") from exc

        # Claim the intent briefly; never hold a database lock while calling an RPC.
        async with pool().acquire() as conn:
            async with conn.transaction():
                intent = await conn.fetchrow(
                    """
                    SELECT pi.*,pm.chain_id,pm.rpc_url,pm.explorer_url,pm.token_address,
                           pm.token_symbol AS method_symbol
                    FROM payment_intents pi JOIN payment_methods pm ON pm.id=pi.payment_method_id
                    WHERE pi.id=$1 AND pi.telegram_id=$2 FOR UPDATE OF pi
                    """, intent_uuid, int(telegram_id)
                )
                if not intent:
                    raise PaymentError("Purchase request not found.")
                if intent["status"] in {"completed", "paid"}:
                    old = await conn.fetchrow("SELECT tx_hash,credited_credits,amount FROM payments WHERE intent_id=$1", intent_uuid)
                    return {
                        "already_paid": True,
                        "credits": int((old["credited_credits"] if old else 0) or intent["credits"]),
                        "amount": str(old["amount"]) if old else str(intent["expected_amount"]),
                        "tx_hash": old["tx_hash"] if old else None,
                    }
                if intent["status"] == "sweeping":
                    raise PaymentError("Payment is already being processed. Please retry shortly.")
                if intent["status"] != "pending":
                    raise PaymentError("This purchase request is no longer active. Create a new one or contact support if you already sent funds.")
                duplicate = await conn.fetchrow("SELECT id FROM payments WHERE tx_hash=$1", tx_hash)
                if duplicate:
                    raise PaymentError("This transaction has already been used.")
                await conn.execute("UPDATE payment_intents SET status='verifying',updated_at=NOW() WHERE id=$1", intent_uuid)

        method = dict(intent)
        try:
            w3 = await self._web3_for_method(method)
            receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, tx_hash)
            if int(receipt.get("status", 0)) != 1:
                raise PaymentError("The transaction failed on-chain.")
            latest = await asyncio.to_thread(lambda: w3.eth.block_number)
            confirmations = int(latest) - int(receipt["blockNumber"]) + 1
            if confirmations < self.confirmations_required:
                raise PaymentError(f"Not enough confirmations yet ({confirmations}/{self.confirmations_required}).")
            contract_address = Web3.to_checksum_address(str(intent["token_address"]))
            contract = w3.eth.contract(address=contract_address, abi=TRANSFER_ABI)
            events = await asyncio.to_thread(
                lambda: contract.events.Transfer().process_receipt(receipt, errors=DISCARD)
            )
            expected_raw = int(Decimal(str(intent["expected_amount"])) * (Decimal(10) ** int(intent["token_decimals"])))
            recipient = Web3.to_checksum_address(str(intent["deposit_address"]))
            matching = [
                event for event in events
                if Web3.to_checksum_address(event["address"]) == contract_address
                and Web3.to_checksum_address(event["args"]["to"]) == recipient
            ]
            paid_raw = sum(int(event["args"]["value"]) for event in matching)
            if paid_raw < expected_raw:
                raise PaymentError("The transaction does not contain enough matching tokens sent to your deposit wallet.")
            sender = Web3.to_checksum_address(matching[0]["args"]["from"])
            paid_amount = Decimal(paid_raw) / (Decimal(10) ** int(intent["token_decimals"]))
            credited_credits = credits_for_deposit(paid_amount, int(intent["credits_per_usd"]))
            if credited_credits < int(intent["credits"]):
                raise PaymentError("The confirmed deposit is below the requested credit value.")
            async with pool().acquire() as conn:
                async with conn.transaction():
                    locked = await conn.fetchrow("SELECT status FROM payment_intents WHERE id=$1 FOR UPDATE", intent_uuid)
                    if not locked or locked["status"] != "verifying":
                        raise PaymentError("Purchase state changed; contact support if funds were sent.")
                    payment_row = await conn.fetchrow(
                        """
                        INSERT INTO payments(intent_id,telegram_id,payment_method_id,tx_hash,
                          sender_address,recipient_address,amount,block_number,confirmations,credited_credits,status)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'sweeping') RETURNING id
                        """,
                        intent_uuid, int(telegram_id), int(intent["payment_method_id"]), tx_hash,
                        sender, recipient, paid_amount, int(receipt["blockNumber"]), confirmations, credited_credits,
                    )
                    await conn.execute("UPDATE payment_intents SET status='sweeping',updated_at=NOW() WHERE id=$1", intent_uuid)
            sweep_hash, gas_hash = await self._sweep_deposit(dict(intent), method, int(payment_row['id']))
            async with pool().acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE payments SET status='swept',sweep_tx_hash=$2,updated_at=NOW() WHERE intent_id=$1",
                        intent_uuid, sweep_hash,
                    )
                    await conn.execute(
                        "UPDATE payment_intents SET status='completed',checkout_active=FALSE,updated_at=NOW() WHERE id=$1",
                        intent_uuid,
                    )
                    commission_notice = await self._credit_verified_payment(
                        conn, dict(intent), tx_hash, paid_amount, credited_credits,
                        int(intent["chain_id"]), str(intent["method_symbol"])
                    )
            return {"already_paid": False, "credits": credited_credits, "requested_credits": int(intent["credits"]), "amount": str(paid_amount),
                    "purpose": str(intent.get("purpose") or "credits"), "plan_id": intent.get("plan_id"),
                    "referral_commission": commission_notice,
                    "symbol": str(intent["method_symbol"]), "tx_hash": tx_hash,
                    "sweep_tx_hash": sweep_hash, "gas_tx_hash": gas_hash,
                    "explorer_url": str(intent["explorer_url"])}
        except Exception as exc:
            async with pool().acquire() as conn:
                async with conn.transaction():
                    current = await conn.fetchrow("SELECT status FROM payment_intents WHERE id=$1 FOR UPDATE", intent_uuid)
                    if current and current["status"] == "verifying":
                        await conn.execute("UPDATE payment_intents SET status='pending',updated_at=NOW() WHERE id=$1", intent_uuid)
                    elif current and current["status"] == "sweeping":
                        await conn.execute(
                            "UPDATE payments SET status='sweep_failed',updated_at=NOW() WHERE intent_id=$1",
                            intent_uuid,
                        )
            if isinstance(exc, PaymentError):
                raise
            raise PaymentError(f"Payment was detected but processing needs attention: {exc}") from exc

    async def retry_sweep(self, payment_id: int) -> dict[str, Any]:
        async with pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT p.*,pi.id AS intent_uuid,pi.credits,pi.expected_amount,pi.token_symbol,
                           pi.token_decimals,pi.deposit_address,pi.telegram_id,pi.purpose,pi.plan_id,
                           pm.chain_id,pm.rpc_url,pm.explorer_url,pm.token_address,
                           pm.token_symbol AS method_symbol
                    FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
                    JOIN payment_methods pm ON pm.id=p.payment_method_id
                    WHERE p.id=$1 AND (
                        p.status='sweep_failed'
                        OR (p.status='sweeping' AND p.updated_at < NOW()-INTERVAL '10 minutes')
                    )
                    FOR UPDATE OF p
                    """, int(payment_id)
                )
                if not row:
                    raise PaymentError("No failed or stale sweep found for that payment ID.")
                await conn.execute("UPDATE payments SET status='sweeping',updated_at=NOW() WHERE id=$1",
                                   int(payment_id))
        intent = dict(row)
        sweep_hash = str(row["sweep_tx_hash"]) if row["sweep_tx_hash"] else None
        gas_hash = None
        try:
            method = intent
            if sweep_hash:
                # Reconcile a previously broadcast sweep before ever sending another.
                w3 = await self._web3_for_method(method)
                receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, sweep_hash)
                if int(receipt.get("status", 0)) == 1:
                    contract = w3.eth.contract(
                        address=Web3.to_checksum_address(str(row["token_address"])),
                        abi=TRANSFER_ABI,
                    )
                    events = await asyncio.to_thread(
                        lambda: contract.events.Transfer().process_receipt(receipt, errors=DISCARD)
                    )
                    deposit = Web3.to_checksum_address(str(row["deposit_address"]))
                    treasury = Web3.to_checksum_address(get_settings().TREASURY_ADDRESS)
                    swept_raw = sum(
                        int(event["args"]["value"]) for event in events
                        if Web3.to_checksum_address(event["address"]) == Web3.to_checksum_address(str(row["token_address"]))
                        and Web3.to_checksum_address(event["args"]["from"]) == deposit
                        and Web3.to_checksum_address(event["args"]["to"]) == treasury
                    )
                    # Reconcile against the actual verified deposit, not the checkout minimum.
                    # Users may send a little extra (e.g. 5.12 USDC for a 5.00 plan).
                    deposited_raw = int(
                        Decimal(str(row["amount"])) * (Decimal(10) ** int(row["token_decimals"]))
                    )
                    # The receipt itself is the authoritative proof that this payment
                    # reached Treasury. Do not require the deposit wallet to be empty:
                    # a later/dust balance must not invalidate an already completed sweep.
                    if swept_raw < deposited_raw:
                        raise PaymentError(
                            "Stored sweep transaction does not transfer the full recorded deposit to Treasury; manual review required."
                        )
                else:
                    await pool().execute(
                        "UPDATE payments SET sweep_tx_hash=NULL WHERE id=$1",
                        int(payment_id),
                    )
                    sweep_hash = None
            if not sweep_hash:
                sweep_hash, gas_hash = await self._sweep_deposit(intent, method, int(payment_id))
            async with pool().acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE payments SET status='swept',sweep_tx_hash=$2,updated_at=NOW() WHERE id=$1",
                        int(payment_id), sweep_hash,
                    )
                    if str(row["purpose"] or "credits") == "gas":
                        await conn.execute(
                            "UPDATE payment_intents SET status='completed',checkout_active=FALSE,updated_at=NOW() WHERE id=$1",
                            row["intent_uuid"],
                        )
                    else:
                        await conn.execute(
                            "UPDATE payment_intents SET status='completed',updated_at=NOW() WHERE id=$1",
                            row["intent_uuid"],
                        )
                    await self._credit_verified_payment(
                        conn,
                        {"id": row["intent_uuid"], "telegram_id": row["telegram_id"], "credits": int(row["credited_credits"] or row["credits"]),
                         "purpose": str(row["purpose"] or "credits"), "plan_id": row["plan_id"]},
                        str(row["tx_hash"]), Decimal(str(row["amount"])), int(row["credited_credits"] or row["credits"]),
                        int(row["chain_id"]), str(row["method_symbol"]),
                    )
            return {"sweep_tx_hash": sweep_hash, "gas_tx_hash": gas_hash, "credits": int(row["credited_credits"] or row["credits"]),
                    "purpose": str(row["purpose"] or "credits"), "plan_id": row["plan_id"],
                    "telegram_id": int(row["telegram_id"])}
        except Exception:
            await pool().execute(
                "UPDATE payments SET status='sweep_failed',updated_at=NOW() WHERE id=$1 AND status='sweeping'",
                int(payment_id),
            )
            raise

    async def ensure_admin_notification_schema(self) -> None:
        await pool().execute("""ALTER TABLE payments
            ADD COLUMN IF NOT EXISTS admin_notification_claimed_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS admin_notification_sent_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS user_notification_claimed_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS user_notification_sent_at TIMESTAMPTZ""")
        await pool().execute("""CREATE TABLE IF NOT EXISTS referral_commission_notification_deliveries (
            reference TEXT PRIMARY KEY,
            referrer_telegram_id BIGINT NOT NULL REFERENCES user_accounts(telegram_id) ON DELETE CASCADE,
            referred_telegram_id BIGINT NOT NULL,
            commission BIGINT NOT NULL CHECK (commission > 0),
            commission_percent INTEGER NOT NULL CHECK (commission_percent >= 0),
            claimed_at TIMESTAMPTZ,
            sent_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")

    async def notify_user_for_payment(self, payment_id: int, bot) -> bool:
        """Send one idempotent purchase confirmation after a verified sweep."""
        if bot is None:
            return False
        await self.ensure_admin_notification_schema()
        claimed = await pool().fetchrow(
            """UPDATE payments SET user_notification_claimed_at=NOW(),updated_at=NOW()
               WHERE id=$1 AND status='swept' AND user_notification_sent_at IS NULL
               AND (user_notification_claimed_at IS NULL OR user_notification_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING id""",
            int(payment_id),
        )
        if not claimed:
            return False
        row = await pool().fetchrow(
            """SELECT p.telegram_id,p.tx_hash,p.amount,p.credited_credits,p.sweep_tx_hash,
                      pi.credits,pi.purpose,pi.plan_id,pm.explorer_url,pm.token_symbol,pm.network_name
               FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
               JOIN payment_methods pm ON pm.id=p.payment_method_id
               WHERE p.id=$1 AND p.status='swept'""",
            int(payment_id),
        )
        if not row:
            await pool().execute(
                "UPDATE payments SET user_notification_claimed_at=NULL WHERE id=$1",
                int(payment_id),
            )
            return False
        telegram_id = int(row["telegram_id"])
        try:
            if str(row["purpose"] or "credits") == "subscription":
                message = (
                    "<b>✓ Successful Purchase</b>\n\n"
                    "Your Crypto Pay subscription payment has been received successfully.\n"
                    "Your subscription is active."
                )
                keyboard = None
            elif str(row["purpose"] or "credits") == "gas":
                balance = await gas_service.get_balance(telegram_id)
                amount_usd = Decimal(str(row["amount"]))
                sweep_hash = str(row.get("sweep_tx_hash") or "").strip()
                explorer = str(row.get("explorer_url") or "").rstrip("/")
                sweep_link = (
                    f'<a href="{html.escape(explorer + "/tx/" + sweep_hash, quote=True)}">Open Treasury Sweep</a>'
                    if sweep_hash and explorer else "Treasury sweep confirmed"
                )
                message = (
                    "<b>✓ Gas Deposit Confirmed</b>\n\n"
                    f"Received: <b>{amount_usd:,.8f} {html.escape(str(row.get('token_symbol') or 'USD'))}</b>\n"
                    f"Network: <b>{html.escape(str(row.get('network_name') or 'Crypto Pay'))}</b>\n"
                    f"Added: <b>${amount_usd:,.2f} USD Gas</b>\n"
                    f"Available Gas: <b>${balance:,.2f} USD</b>\n\n"
                    f"{sweep_link}"
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success", text="My Gas", callback_data="gas:open"),
                ]])
            else:
                credits = int(row["credited_credits"] or row["credits"] or 0)
                bonus_row = await pool().fetchrow(
                    "SELECT COALESCE(SUM(amount),0) AS bonus FROM credit_ledger WHERE reference=$1",
                    f"credit-purchase-bonus-50:payment:{row['tx_hash']}",
                )
                bonus = int(bonus_row["bonus"] or 0) if bonus_row else 0
                bonus_line = f"50% Bonus: <b>+{bonus:,} G•C</b>\n" if bonus > 0 else ""
                message = (
                    "<b>✓ Successful Purchase</b>\n\n"
                    "Your Crypto Pay payment has been received successfully.\n\n"
                    f"Purchased: <b>{credits:,} credits</b>\n"
                    f"{bonus_line}"
                    f"Total credited: <b>{credits + bonus:,} credits</b>\n\n"
                    "Thank you for purchasing Noyra Credits!"
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(style="success", text="My Dashboard", callback_data="user_dashboard:open"),
                    InlineKeyboardButton(style="success", text="My Credits", callback_data="credits:open"),
                ]])
            await bot.send_message(
                telegram_id, message, parse_mode="HTML", reply_markup=keyboard
            )
            await pool().execute(
                """UPDATE payments SET user_notification_sent_at=NOW(),
                   user_notification_claimed_at=NULL,updated_at=NOW()
                   WHERE id=$1 AND user_notification_sent_at IS NULL""",
                int(payment_id),
            )
            return True
        except Exception:
            await pool().execute(
                "UPDATE payments SET user_notification_claimed_at=NULL WHERE id=$1 AND user_notification_sent_at IS NULL",
                int(payment_id),
            )
            logger.warning("Crypto Pay purchase notification failed for Noyra user %s", telegram_id, exc_info=True)
            return False

    async def notify_admin_for_payment_id(self, payment_id: int, bot) -> bool:
        await self.ensure_admin_notification_schema()
        return await self._notify_super_admin_payment(int(payment_id), bot)

    async def _notify_super_admin_payment(self, payment_id: int, bot) -> bool:
        if bot is None:
            return False
        claimed = await pool().fetchrow(
            """UPDATE payments SET admin_notification_claimed_at=NOW(),updated_at=NOW()
               WHERE id=$1 AND status='swept' AND admin_notification_sent_at IS NULL
               AND (admin_notification_claimed_at IS NULL OR admin_notification_claimed_at < NOW()-INTERVAL '5 minutes')
               RETURNING id""", int(payment_id),
        )
        if not claimed:
            return False
        row = await pool().fetchrow(
            """SELECT p.id,p.telegram_id,p.tx_hash,p.amount,p.credited_credits,p.sweep_tx_hash,
                      pi.credits,pi.purpose,pi.plan_id,pm.display_name,pm.explorer_url,
                      pm.token_symbol,pm.network_name
               FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
               JOIN payment_methods pm ON pm.id=p.payment_method_id
               WHERE p.id=$1 AND p.status='swept'""", int(payment_id),
        )
        if not row:
            await pool().execute("UPDATE payments SET admin_notification_claimed_at=NULL WHERE id=$1", int(payment_id))
            return False
        if str(row["purpose"] or "credits") == "subscription":
            title, detail = "Subscription Purchase Confirmed", f"Plan: <b>{html.escape(str(row['plan_id'] or 'Subscription'))}</b>"
        elif str(row["purpose"] or "credits") == "gas":
            title = "Gas Deposit Confirmed"
            detail = (
                f"Gas credited: <b>${Decimal(str(row['amount'])):,.2f} USD</b>\n"
                f"Token: <b>{html.escape(str(row.get('token_symbol') or 'USD'))}</b> · "
                f"Network: <b>{html.escape(str(row.get('network_name') or 'Crypto Pay'))}</b>"
            )
        else:
            credits = int(row["credited_credits"] or row["credits"] or 0)
            title, detail = "Crypto Pay Purchase Confirmed", f"Purchased: <b>{credits:,} credits</b>"
        paid_amount = html.escape(f"{Decimal(str(row['amount'])):,.2f}")
        sweep_hash = str(row.get("sweep_tx_hash") or "").strip()
        explorer = str(row.get("explorer_url") or "").rstrip("/")
        sweep_link = (
            f'\n<a href="{html.escape(explorer + "/tx/" + sweep_hash, quote=True)}">Open Treasury Sweep</a>'
            if sweep_hash and explorer else ""
        ) if str(row["purpose"] or "credits") == "gas" else ""
        message = (
            f"💳 <b>{title}</b>\n\nPayment method: <b>{html.escape(str(row['display_name'] or 'Crypto Pay'))}</b>\n"
            f"Telegram ID: <code>{int(row['telegram_id'])}</code>\n{detail}\n"
            f"Paid: <b>{paid_amount}</b>\n"
            f"Payment Ref: <code>{html.escape(str(row['tx_hash'] or 'Unavailable'))}</code>"
            f"{sweep_link}"
        )
        admin_ids = list(get_settings().super_admin_ids)
        if not admin_ids:
            await pool().execute("UPDATE payments SET admin_notification_claimed_at=NULL WHERE id=$1", int(payment_id))
            return False
        all_sent = True
        for admin_id in admin_ids:
            try:
                await bot.send_message(int(admin_id), message, parse_mode="HTML")
            except Exception:
                all_sent = False
                logger.warning("Could not notify Super Admin %s about Crypto Pay payment %s", admin_id, payment_id, exc_info=True)
        if all_sent:
            await pool().execute(
                """UPDATE payments SET admin_notification_sent_at=NOW(),
                   admin_notification_claimed_at=NULL,updated_at=NOW()
                   WHERE id=$1 AND admin_notification_sent_at IS NULL""", int(payment_id),
            )
            return True
        await pool().execute("UPDATE payments SET admin_notification_claimed_at=NULL WHERE id=$1", int(payment_id))
        return False

    async def notify_unalerted_referral_commissions(self, bot) -> int:
        """Deliver credited referral commissions with durable claims and automatic retries."""
        if bot is None:
            return 0
        await self.ensure_admin_notification_schema()
        rows = await pool().fetch(
            """SELECT reference FROM referral_commission_notification_deliveries
               WHERE sent_at IS NULL
                 AND (claimed_at IS NULL OR claimed_at < NOW()-INTERVAL '5 minutes')
               ORDER BY created_at,reference LIMIT 100"""
        )
        sent = 0
        for row in rows:
            reference = str(row["reference"])
            claimed = await pool().fetchrow(
                """UPDATE referral_commission_notification_deliveries
                   SET claimed_at=NOW(),attempts=attempts+1,updated_at=NOW()
                   WHERE reference=$1 AND sent_at IS NULL
                     AND (claimed_at IS NULL OR claimed_at < NOW()-INTERVAL '5 minutes')
                   RETURNING referrer_telegram_id,commission,commission_percent""",
                reference,
            )
            if not claimed:
                continue
            try:
                await bot.send_message(
                    int(claimed["referrer_telegram_id"]),
                    "🎉 <b>Referral commission received!</b>\n\n"
                    f"+{int(claimed['commission']):,} credits ({int(claimed['commission_percent'])}%).",
                    parse_mode="HTML",
                )
            except Exception as exc:
                await pool().execute(
                    """UPDATE referral_commission_notification_deliveries
                       SET claimed_at=NULL,last_error=$2,updated_at=NOW()
                       WHERE reference=$1 AND sent_at IS NULL""",
                    reference, str(exc)[:500],
                )
                logger.warning("Referral commission notification failed for %s; it will retry", reference, exc_info=True)
            else:
                await pool().execute(
                    """UPDATE referral_commission_notification_deliveries
                       SET sent_at=NOW(),claimed_at=NULL,last_error=NULL,updated_at=NOW()
                       WHERE reference=$1 AND sent_at IS NULL""",
                    reference,
                )
                sent += 1
        return sent

    async def notify_unalerted_swept_payments(self, bot) -> int:
        await self.ensure_admin_notification_schema()
        rows = await pool().fetch(
            """SELECT id FROM payments WHERE status='swept'
               AND admin_notification_sent_at IS NULL ORDER BY created_at DESC, id DESC LIMIT 50"""
        )
        sent = 0
        for row in rows:
            if await self._notify_super_admin_payment(int(row["id"]), bot):
                sent += 1
        return sent

    async def notify_unnotified_swept_payments(self, bot) -> int:
        """Retry user confirmations for completed Crypto Pay purchases, newest first."""
        await self.ensure_admin_notification_schema()
        rows = await pool().fetch(
            """SELECT id FROM payments
               WHERE status='swept' AND user_notification_sent_at IS NULL
               ORDER BY created_at DESC, id DESC LIMIT 50"""
        )
        sent = 0
        for row in rows:
            if await self.notify_user_for_payment(int(row["id"]), bot):
                sent += 1
        return sent

    async def notify_admin_for_tx_hash(self, tx_hash: str, bot) -> bool:
        await self.ensure_admin_notification_schema()
        row = await pool().fetchrow(
            "SELECT id FROM payments WHERE tx_hash=$1 AND status='swept' ORDER BY id DESC LIMIT 1",
            str(tx_hash),
        )
        return bool(row and await self._notify_super_admin_payment(int(row["id"]), bot))

    async def list_payments(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        allowed = {"sweep_pending", "sweeping", "sweep_failed", "swept"}
        if status is not None and status not in allowed:
            raise PaymentError("Invalid payment status filter.")
        where = "WHERE p.status=$1" if status else ""
        args = [status, max(1, min(int(limit), 100))] if status else [max(1, min(int(limit), 100))]
        rows = await pool().fetch(
            f"""
            SELECT p.id,p.telegram_id,p.tx_hash,p.amount,p.status,p.sweep_tx_hash,p.created_at,
                   COALESCE(NULLIF(p.credited_credits,0),pi.credits) AS credits,pm.display_name,pm.explorer_url
            FROM payments p JOIN payment_intents pi ON pi.id=p.intent_id
            JOIN payment_methods pm ON pm.id=p.payment_method_id
            {where} ORDER BY p.id DESC LIMIT ${"2" if status else "1"}
            """, *args
        )
        return [dict(row) for row in rows]

    async def set_payment_mode(self, enabled: bool) -> None:
        if enabled:
            settings = get_settings()
            if not settings.PAYMENT_MODE_ENABLED:
                raise PaymentError("Paid mode is locked. Set PAYMENT_MODE_ENABLED=true in Railway only after live payment and sweep testing.")
            if not settings.TREASURY_ADDRESS.strip() or not settings.GAS_WALLET_PRIVATE_KEY.strip() or not settings.WALLET_ENCRYPTION_KEY.strip():
                raise PaymentError("Set WALLET_ENCRYPTION_KEY, GAS_WALLET_PRIVATE_KEY and TREASURY_ADDRESS before enabling paid mode.")
            if not Web3.is_address(settings.TREASURY_ADDRESS):
                raise PaymentError("TREASURY_ADDRESS is not a valid EVM address.")
            self._require_encryption()
            try:
                gas_account = Account.from_key(settings.GAS_WALLET_PRIVATE_KEY.strip())
            except Exception as exc:
                raise PaymentError("GAS_WALLET_PRIVATE_KEY is not a valid EVM private key.") from exc
            methods = await self.list_methods(enabled_only=True)
            if not methods:
                raise PaymentError("At least one payment method must be enabled.")
            for method in methods:
                w3 = await self._web3_for_method(method)
                gas_balance = await asyncio.to_thread(w3.eth.get_balance, gas_account.address)
                if int(gas_balance) <= 0:
                    raise PaymentError(
                        f"Gas wallet has no native gas funds on {method['network_name']}. "
                        "Disable unused networks or fund the gas wallet on each enabled chain."
                    )
            await pool().execute(
                "INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_checkout_ready','true',NOW()) ON CONFLICT(key) DO UPDATE SET value='true',updated_at=NOW()"
            )
        await pool().execute(
            "INSERT INTO bot_settings(key,value,updated_at) VALUES('payment_mode_enabled',$1,NOW()) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()",
            "true" if enabled else "false",
        )

    async def payment_mode(self) -> bool:
        row = await pool().fetchrow("SELECT value FROM bot_settings WHERE key='payment_mode_enabled'")
        return bool(row and str(row["value"]).lower() == "true")


payment_service = PaymentService()
