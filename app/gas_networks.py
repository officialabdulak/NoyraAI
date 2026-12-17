from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

from eth_account import Account
from eth_account.signers.local import LocalAccount
from cryptography.fernet import Fernet, InvalidToken
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from web3.exceptions import TransactionNotFound

from .config import get_settings


WEI_PER_NATIVE = Decimal(10) ** 18


class GasNetworkError(RuntimeError):
    """A chain operation failed; definitive_failure controls safe refunds."""

    def __init__(
        self,
        message: str,
        *,
        definitive_failure: bool = False,
        actual_network_fee_native: Decimal | int | str = "0",
        manual_review: bool = False,
    ):
        super().__init__(message)
        self.definitive_failure = bool(definitive_failure)
        self.actual_network_fee_native = Decimal(str(actual_network_fee_native))
        self.manual_review = bool(manual_review)


@dataclass(frozen=True)
class NativeTransferEstimate:
    asset: str
    network: str
    chain_id: int
    explorer_url: str
    wallet_address: str
    destination_address: str
    gas_limit: int
    max_fee_per_gas: int
    network_fee_native: Decimal
    network_fee_usd: Decimal


@dataclass(frozen=True)
class NativeTransferResult:
    tx_hash: str
    explorer_url: str
    gas_used: int
    effective_gas_price: int
    network_fee_native: Decimal


_NETWORKS: dict[str, dict[str, Any]] = {
    "ETH": {
        "network": "Ethereum",
        "chain_id": 1,
        "rpc_setting": "ETHEREUM_RPC_URL",
        "explorer": "https://etherscan.io",
        "poa": False,
    },
    "BNB": {
        "network": "BNB Smart Chain",
        "chain_id": 56,
        "rpc_setting": "BNB_RPC_URL",
        "explorer": "https://bscscan.com",
        "poa": True,
    },
}


def supported_evm_assets() -> tuple[str, ...]:
    return tuple(_NETWORKS)


def _network_config(asset: str, chain_id: int | None = None) -> dict[str, Any] | None:
    symbol = str(asset or "").strip().upper()
    base = _NETWORKS.get(symbol)
    if not base:
        return None
    settings = get_settings()
    testnet = {
        "ETH": {
            **base,
            "network": "Ethereum Sepolia",
            "chain_id": 11155111,
            "rpc_setting": "ETHEREUM_SEPOLIA_RPC_URL",
            "explorer": "https://sepolia.etherscan.io",
        },
        "BNB": {
            **base,
            "network": "BNB Smart Chain Testnet",
            "chain_id": 97,
            "rpc_setting": "BNB_TESTNET_RPC_URL",
            "explorer": "https://testnet.bscscan.com",
        },
    }[symbol]
    if chain_id is not None:
        if int(chain_id) == int(base["chain_id"]):
            return dict(base)
        if int(chain_id) == int(testnet["chain_id"]):
            return dict(testnet)
        return None
    return dict(testnet if settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY else base)

def validate_native_destination(asset: str, destination: str) -> str:
    symbol = str(asset or "").strip().upper()
    if symbol not in _NETWORKS:
        raise GasNetworkError("Native purchases are not yet available for this asset.")
    if not Web3.is_address(str(destination or "").strip()):
        raise GasNetworkError(f"Enter a valid {symbol} destination address.")
    return Web3.to_checksum_address(str(destination).strip())


def _hot_account() -> LocalAccount:
    settings = get_settings()
    private_key = str(settings.GAS_WALLET_PRIVATE_KEY or "").strip()
    if not private_key or private_key == "0":
        raise GasNetworkError("The EVM Gas hot wallet is not configured.")
    try:
        return Account.from_key(private_key)
    except Exception as exc:
        raise GasNetworkError("The configured EVM Gas hot wallet key is invalid.") from exc


def _fernet() -> Fernet:
    key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
    if not key:
        raise GasNetworkError("The wallet encryption key is not configured.")
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise GasNetworkError("The wallet encryption key is invalid.") from exc


class EvmNativeGasAdapter:
    """Native ETH/BNB transfer adapter with quote-bound fees and receipt checks."""

    async def _web3(self, asset: str, chain_id: int | None = None) -> tuple[Web3, dict[str, Any]]:
        symbol = str(asset or "").strip().upper()
        network = _network_config(symbol, chain_id)
        if not network:
            raise GasNetworkError("Only ETH and BNB native transfers are enabled in this adapter.")
        rpc_url = str(getattr(get_settings(), network["rpc_setting"], "") or "").strip()
        if not rpc_url.startswith("https://"):
            raise GasNetworkError(f"The {network['network']} RPC endpoint is not configured securely.")
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 20}))
        if network["poa"]:
            w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        connected = await asyncio.to_thread(w3.is_connected)
        if not connected:
            raise GasNetworkError(f"Could not connect to {network['network']} RPC.")
        chain_id = int(await asyncio.to_thread(lambda: w3.eth.chain_id))
        if chain_id != int(network["chain_id"]):
            raise GasNetworkError(
                f"The {network['network']} RPC returned chain ID {chain_id}; expected {network['chain_id']}."
            )
        return w3, network

    async def estimate_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        amount = Decimal(str(native_amount))
        market_price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not market_price.is_finite() or market_price <= 0:
            raise GasNetworkError("The native transfer amount or market price is invalid.")
        w3, network = await self._web3(symbol)
        account = _hot_account()
        amount_wei = int(amount * WEI_PER_NATIVE)
        gas_price = int(await asyncio.to_thread(lambda: w3.eth.gas_price))
        # Reserve a 20% price buffer at quote time and use this exact ceiling
        # when signing, so the eventual network fee cannot exceed the quote.
        max_fee_per_gas = max(1, int(Decimal(gas_price) * Decimal("1.20")))
        draft = {
            "from": account.address,
            "to": target,
            "value": amount_wei,
            "chainId": int(network["chain_id"]),
            "gasPrice": max_fee_per_gas,
        }
        estimate = int(await asyncio.to_thread(w3.eth.estimate_gas, draft))
        gas_limit = max(21000, int(Decimal(estimate) * Decimal("1.20")))
        fee_wei = gas_limit * max_fee_per_gas
        fee_native = Decimal(fee_wei) / WEI_PER_NATIVE
        fee_usd = (fee_native * market_price).quantize(
            Decimal("0.00000001"), rounding=ROUND_CEILING
        )
        wallet_balance = int(await asyncio.to_thread(w3.eth.get_balance, account.address))
        if wallet_balance < amount_wei + fee_wei:
            raise GasNetworkError("The EVM Gas hot wallet does not have enough funds for this transfer and network fee.")
        return NativeTransferEstimate(
            asset=symbol,
            network=str(network["network"]),
            chain_id=int(network["chain_id"]),
            explorer_url=str(network["explorer"]),
            wallet_address=account.address,
            destination_address=target,
            gas_limit=gas_limit,
            max_fee_per_gas=max_fee_per_gas,
            network_fee_native=fee_native,
            network_fee_usd=fee_usd,
        )

    async def broadcast_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate,
        *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        if symbol != estimate.asset or target != estimate.destination_address:
            raise GasNetworkError("The saved Gas quote does not match the requested transfer.")
        w3, network = await self._web3(symbol, estimate.chain_id)
        if int(network["chain_id"]) != int(estimate.chain_id):
            raise GasNetworkError("The saved Gas quote is for a different network.")
        account = _hot_account()
        if account.address.lower() != str(estimate.wallet_address).lower():
            raise GasNetworkError("The EVM hot wallet changed after this quote was created.")
        amount_wei = int(Decimal(str(native_amount)) * WEI_PER_NATIVE)
        nonce = int(await asyncio.to_thread(w3.eth.get_transaction_count, account.address, "pending"))
        tx = {
            "from": account.address,
            "to": target,
            "value": amount_wei,
            "nonce": nonce,
            "chainId": int(network["chain_id"]),
            "gas": int(estimate.gas_limit),
            "gasPrice": int(estimate.max_fee_per_gas),
        }
        required = amount_wei + int(estimate.gas_limit) * int(estimate.max_fee_per_gas)
        balance = int(await asyncio.to_thread(w3.eth.get_balance, account.address))
        if balance < required:
            raise GasNetworkError("The EVM Gas hot-wallet balance changed and no longer covers this quote.")
        signed = account.sign_transaction(tx)
        raw = bytes(signed.raw_transaction)
        tx_hash = Web3.to_hex(Web3.keccak(raw))
        try:
            encrypted_raw = _fernet().encrypt(raw).decode("utf-8")
        except Exception as exc:
            raise GasNetworkError("Could not securely prepare the signed Gas transaction.") from exc

        # The quote state and deterministic transaction hash are stored before
        # broadcast. A retry can resend the exact same signed transaction.
        await persist_before_broadcast(tx_hash, encrypted_raw)
        try:
            submitted = await asyncio.to_thread(w3.eth.send_raw_transaction, raw)
            if Web3.to_hex(submitted).lower() != tx_hash.lower():
                raise GasNetworkError("The RPC returned an unexpected transaction hash.")
        except Exception as exc:
            # A timeout or 'already known' response is ambiguous; never refund
            # until the saved hash has a confirmed failed receipt.
            try:
                await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
            except Exception:
                raise GasNetworkError(
                    "The transaction broadcast result is uncertain. The reservation remains held while Noyra checks the saved hash."
                ) from exc

        try:
            receipt = await asyncio.to_thread(w3.eth.wait_for_transaction_receipt, tx_hash, 180)
        except Exception as exc:
            raise GasNetworkError(
                "The transaction was broadcast but its receipt is still pending. The reservation remains held."
            ) from exc
        gas_used = int(receipt.get("gasUsed", 0))
        effective_price = int(receipt.get("effectiveGasPrice", estimate.max_fee_per_gas))
        actual_fee_native = Decimal(gas_used * effective_price) / WEI_PER_NATIVE
        if int(receipt.get("status", 0)) != 1:
            raise GasNetworkError(
                "The native Gas transaction failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=actual_fee_native,
            )
        transaction = await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
        if (
            Web3.to_checksum_address(transaction["to"]) != target
            or int(transaction["value"]) != amount_wei
            or int(transaction["chainId"]) != int(network["chain_id"])
        ):
            raise GasNetworkError("The confirmed transaction does not match the saved Gas purchase.", manual_review=True)
        if actual_fee_native > estimate.network_fee_native:
            raise GasNetworkError(
                "The confirmed network fee exceeded the reserved quote; manual reconciliation is required.",
                manual_review=True,
            )
        return NativeTransferResult(
            tx_hash=tx_hash,
            explorer_url=str(network["explorer"]),
            gas_used=gas_used,
            effective_gas_price=effective_price,
            network_fee_native=actual_fee_native,
        )

    async def reconcile_saved_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        tx_hash: str,
        encrypted_signed_tx: str,
        estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        """Check or safely rebroadcast the exact persisted transaction after a restart."""
        symbol = str(asset or "").strip().upper()
        target = validate_native_destination(symbol, destination)
        if symbol != estimate.asset or target != estimate.destination_address:
            raise GasNetworkError("The saved Gas transaction does not match its quote.")
        w3, network = await self._web3(symbol, estimate.chain_id)
        if int(network["chain_id"]) != int(estimate.chain_id):
            raise GasNetworkError("The saved Gas transaction belongs to a different chain.")
        expected_hash = Web3.to_hex(hexstr=str(tx_hash)).lower()
        try:
            receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, expected_hash)
        except TransactionNotFound:
            try:
                await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
                return None
            except Exception:
                raw = self.decrypt_saved_transaction(encrypted_signed_tx)
                try:
                    submitted = await asyncio.to_thread(w3.eth.send_raw_transaction, raw)
                    if Web3.to_hex(submitted).lower() != expected_hash:
                        raise GasNetworkError("The RPC returned an unexpected hash for the saved transaction.")
                except Exception:
                    try:
                        await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
                        return None
                    except Exception as exc:
                        raise GasNetworkError(
                            "The saved transaction is not currently visible on the network. Its reservation remains held for manual reconciliation."
                        ) from exc
                return None
        gas_used = int(receipt.get("gasUsed", 0))
        effective_price = int(receipt.get("effectiveGasPrice", estimate.max_fee_per_gas))
        actual_fee_native = Decimal(gas_used * effective_price) / WEI_PER_NATIVE
        if int(receipt.get("status", 0)) != 1:
            raise GasNetworkError(
                "The native Gas transaction failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=actual_fee_native,
            )
        transaction = await asyncio.to_thread(w3.eth.get_transaction, expected_hash)
        amount_wei = int(Decimal(str(native_amount)) * WEI_PER_NATIVE)
        if (
            Web3.to_checksum_address(transaction["to"]) != target
            or int(transaction["value"]) != amount_wei
            or int(transaction["chainId"]) != int(network["chain_id"])
        ):
            raise GasNetworkError("The confirmed transaction does not match the saved Gas purchase.")
        if actual_fee_native > estimate.network_fee_native:
            raise GasNetworkError("The actual network fee exceeded the reserved quote.", manual_review=True)
        return NativeTransferResult(
            tx_hash=expected_hash,
            explorer_url=str(network["explorer"]),
            gas_used=gas_used,
            effective_gas_price=effective_price,
            network_fee_native=actual_fee_native,
        )

    def decrypt_saved_transaction(self, encrypted_signed_tx: str) -> bytes:
        try:
            return _fernet().decrypt(str(encrypted_signed_tx).encode("utf-8"))
        except (InvalidToken, ValueError, TypeError) as exc:
            raise GasNetworkError("The saved signed Gas transaction could not be authenticated.") from exc


evm_native_gas_adapter = EvmNativeGasAdapter()
