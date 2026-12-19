from __future__ import annotations

import asyncio
import hashlib
import json
import math
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

import httpx
from eth_account import Account
from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings
from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult
from .gas_wallets import validate_non_evm_wallet


SUN = Decimal(1_000_000)
TRON_MAINNET_CHAIN_ID = 728126428
TRON_SHASTA_CHAIN_ID = 2494104990


def _b58decode(value: str) -> bytes:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in value:
        if char not in alphabet:
            raise ValueError("invalid base58")
        number = number * 58 + alphabet.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\\x00" * (len(value) - len(value.lstrip("1"))) + raw


def _address_payload(address: str) -> bytes:
    raw = _b58decode(str(address or "").strip())
    if len(raw) != 25:
        raise ValueError("invalid address length")
    payload, checksum = raw[:-4], raw[-4:]
    expected = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if checksum != expected or payload[0] != 0x41:
        raise ValueError("invalid address checksum or network prefix")
    return payload


def _hex_address(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("T"):
        return _address_payload(text).hex()
    raw = text.lower().removeprefix("0x")
    if len(raw) == 40:
        raw = "41" + raw
    if len(raw) != 42 or not raw.startswith("41"):
        raise ValueError("invalid TRON hex address")
    return raw


class TronNativeGasAdapter:
    """TRX Mainnet/Shasta native transfer adapter with local signing and solidified verification."""

    def _network(self) -> dict[str, Any]:
        testnet = bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
        return {
            "network": "TRON Shasta Testnet" if testnet else "TRON Mainnet",
            "chain_id": TRON_SHASTA_CHAIN_ID if testnet else TRON_MAINNET_CHAIN_ID,
            "rpc_url": "https://api.shasta.trongrid.io" if testnet else "https://api.trongrid.io",
            "explorer": "https://shasta.tronscan.org" if testnet else "https://tronscan.org",
            "testnet": testnet,
        }

    def validate_destination(self, destination: str) -> str:
        try:
            _address_payload(destination)
            return str(destination).strip()
        except Exception as exc:
            raise GasNetworkError("Enter a valid TRON Base58Check address.") from exc

    def _private_key(self) -> str:
        settings = get_settings()
        try:
            wallets = json.loads(str(settings.GAS_NON_EVM_WALLETS_JSON or "{}"))
        except (TypeError, ValueError) as exc:
            raise GasNetworkError("The encrypted non-EVM wallet settings are invalid.") from exc
        if not isinstance(wallets, dict):
            raise GasNetworkError("The encrypted non-EVM wallet settings are invalid.")
        key = str(wallets.get("tron:" + ("testnet" if self._network()["testnet"] else "mainnet")) or "").strip()
        if not key or key == "0":
            raise GasNetworkError("The TRON Gas hot wallet is not configured for this network.")
        try:
            validate_non_evm_wallet("tron", key)
        except Exception as exc:
            raise GasNetworkError("The configured TRON Gas hot-wallet key is invalid.") from exc
        return key.removeprefix("0x")

    def validate_private_key(self, value: str) -> str:
        try:
            return validate_non_evm_wallet("tron", value)
        except Exception as exc:
            raise GasNetworkError("Send a valid 32-byte TRON private key.") from exc

    def _fernet(self) -> Fernet:
        key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
        if not key:
            raise GasNetworkError("The wallet encryption key is not configured.")
        try:
            return Fernet(key.encode())
        except Exception as exc:
            raise GasNetworkError("The wallet encryption key is invalid.") from exc

    async def _post(self, endpoint: str, payload: dict[str, Any]) -> Any:
        url = self._network()["rpc_url"].rstrip("/") + endpoint
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=7.0)) as client:
                response = await client.post(url, json=payload, headers={"accept": "application/json"})
                response.raise_for_status()
                result = response.json()
        except Exception as exc:
            raise GasNetworkError(f"Could not reach the selected TRON RPC ({endpoint}).") from exc
        if not isinstance(result, dict):
            raise GasNetworkError("TRON RPC returned an invalid response.")
        return result

    async def _account(self, address: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, int]]:
        account = await self._post("/wallet/getaccount", {"address": address, "visible": True})
        resources = await self._post("/wallet/getaccountresource", {"address": address, "visible": True})
        params = await self._post("/wallet/getchainparameters", {})
        parameters = params.get("chainParameter")
        if not isinstance(parameters, list):
            raise GasNetworkError("TRON RPC returned invalid chain parameters.")
        values = {
            str(item.get("key")): int(item.get("value") or 0)
            for item in parameters if isinstance(item, dict) and item.get("key")
        }
        return account, resources, values

    @staticmethod
    def _bandwidth(raw_data_hex: str) -> int:
        if not raw_data_hex or len(raw_data_hex) % 2:
            raise GasNetworkError("TRON RPC returned an invalid unsigned transaction.")
        # Serialized transaction = raw_data + signature field + conservative result allowance.
        return math.ceil(len(raw_data_hex) / 2) + 72 + 64

    async def _build(self, sender: str, destination: str, amount_sun: int) -> dict[str, Any]:
        tx = await self._post("/wallet/createtransaction", {
            "owner_address": sender, "to_address": destination,
            "amount": int(amount_sun), "visible": True,
        })
        if tx.get("Error") or not tx.get("txID") or not tx.get("raw_data_hex"):
            raise GasNetworkError("TRON could not construct the quoted TRX transfer.")
        expected = hashlib.sha256(bytes.fromhex(str(tx["raw_data_hex"]))).hexdigest()
        if expected.lower() != str(tx["txID"]).lower():
            raise GasNetworkError("TRON transaction ID does not match its raw transaction data.")
        contracts = ((tx.get("raw_data") or {}).get("contract") or [])
        if len(contracts) != 1 or contracts[0].get("type") != "TransferContract":
            raise GasNetworkError("TRON RPC returned an unexpected transaction type.")
        value = ((contracts[0].get("parameter") or {}).get("value") or {})
        if (
            _hex_address(value.get("owner_address", "")) != _address_payload(sender).hex()
            or _hex_address(value.get("to_address", "")) != _address_payload(destination).hex()
            or int(value.get("amount") or 0) != int(amount_sun)
        ):
            raise GasNetworkError("TRON unsigned transaction does not match the requested sender, recipient, and amount.")
        return tx

    async def estimate_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        if str(asset).upper() != "TRX":
            raise GasNetworkError("The TRON adapter only supports TRX.")
        target = self.validate_destination(destination)
        amount = Decimal(str(native_amount))
        price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
            raise GasNetworkError("The TRX amount or live market price is invalid.")
        key = self._private_key()
        sender = validate_non_evm_wallet("tron", key)
        account, resources, params = await self._account(sender)
        if not account.get("address"):
            raise GasNetworkError("The TRON Gas hot wallet must be activated before purchases can be enabled.")
        amount_sun = int(amount * SUN)
        if amount_sun <= 0:
            raise GasNetworkError("The TRX amount is below the network's smallest unit.")
        tx = await self._build(sender, target, amount_sun)
        bandwidth = self._bandwidth(str(tx["raw_data_hex"]))
        net_available = max(0, int(resources.get("NetLimit") or 0) - int(resources.get("NetUsed") or 0))
        free_available = max(0, int(resources.get("freeNetLimit") or 0) - int(resources.get("freeNetUsed") or 0))
        fee_per_bandwidth = int(params.get("getTransactionFee") or 0)
        if fee_per_bandwidth <= 0:
            raise GasNetworkError("TRON RPC did not return a valid bandwidth fee.")
        recipient, _, _ = await self._account(target)
        if not recipient.get("address"):
            # Unactivated recipients cannot use free bandwidth. Reserve the
            # chain's account-creation fee and its fallback resource charge.
            if "getCreateNewAccountFeeInSystemContract" not in params:
                raise GasNetworkError("TRON RPC did not return the account-creation fee.")
            reserve_sun = int(params["getCreateNewAccountFeeInSystemContract"])
            if net_available < bandwidth:
                if "getCreateAccountFee" not in params:
                    raise GasNetworkError("TRON RPC did not return the account bandwidth fallback fee.")
                reserve_sun += int(params["getCreateAccountFee"])
        elif net_available >= bandwidth or free_available >= bandwidth:
            reserve_sun = 0
        else:
            reserve_sun = bandwidth * fee_per_bandwidth
        reserve_sun = int((Decimal(reserve_sun) * Decimal("1.20")).to_integral_value(rounding=ROUND_CEILING))
        fee_native = Decimal(reserve_sun) / SUN
        balance_sun = int(account.get("balance") or 0)
        if balance_sun < amount_sun + reserve_sun:
            raise GasNetworkError("The TRON Gas hot wallet does not have enough TRX for this transfer and its network-fee reserve.")
        fee_usd = (fee_native * price).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
        network = self._network()
        return NativeTransferEstimate(
            asset="TRX", network=network["network"], chain_id=int(network["chain_id"]),
            explorer_url=network["explorer"], wallet_address=sender,
            destination_address=target, gas_limit=bandwidth, max_fee_per_gas=reserve_sun,
            network_fee_native=fee_native, network_fee_usd=fee_usd,
        )

    def _sign(self, transaction: dict[str, Any], private_key: str) -> dict[str, Any]:
        tx = dict(transaction)
        raw_hex = str(tx.get("raw_data_hex") or "")
        txid = hashlib.sha256(bytes.fromhex(raw_hex)).hexdigest()
        if txid.lower() != str(tx.get("txID") or "").lower():
            raise GasNetworkError("TRON transaction data changed before signing.")
        signed = Account._sign_hash(bytes.fromhex(txid), private_key=private_key)
        signature = bytes(signed.signature)
        recovery = signature[64] - 27 if signature[64] >= 27 else signature[64]
        if recovery not in (0, 1):
            raise GasNetworkError("The TRON signer returned an invalid recovery identifier.")
        tx["signature"] = [(signature[:64] + bytes([recovery])).hex()]
        return tx

    async def _solidified(
        self, txid: str, estimate: NativeTransferEstimate,
        destination: str, amount_sun: int,
    ) -> NativeTransferResult | None:
        body = await self._post("/walletsolidity/gettransactionbyid", {"value": txid})
        if not body or not body.get("txID"):
            return None
        contracts = ((body.get("raw_data") or {}).get("contract") or [])
        if len(contracts) != 1 or contracts[0].get("type") != "TransferContract":
            raise GasNetworkError("The solidified TRON transaction has an unexpected contract type.", manual_review=True)
        value = ((contracts[0].get("parameter") or {}).get("value") or {})
        try:
            sender_hex = _hex_address(value.get("owner_address", ""))
            target_hex = _hex_address(value.get("to_address", ""))
            sent = int(value.get("amount") or 0)
        except Exception as exc:
            raise GasNetworkError("The solidified TRON transaction has invalid transfer data.", manual_review=True) from exc
        if (
            sender_hex != _address_payload(estimate.wallet_address).hex()
            or target_hex != _address_payload(destination).hex()
            or sent != amount_sun
        ):
            raise GasNetworkError("The solidified TRON transfer does not match the saved Gas quote.", manual_review=True)
        info = await self._post("/walletsolidity/gettransactioninfobyid", {"value": txid})
        if not info or str(info.get("id") or "").lower() != txid.lower():
            return None
        if str(info.get("result") or "").upper() == "FAILED":
            raise GasNetworkError("The TRX transfer failed on-chain.", definitive_failure=True,
                                  actual_network_fee_native=Decimal(int(info.get("fee") or 0)) / SUN)
        actual_fee = Decimal(int(info.get("fee") or 0)) / SUN
        if actual_fee > estimate.network_fee_native:
            raise GasNetworkError("The actual TRON fee exceeded the reserved quote; manual reconciliation is required.", manual_review=True)
        return NativeTransferResult(
            tx_hash=txid, explorer_url=estimate.explorer_url + "/#/transaction/" + txid,
            gas_used=int(info.get("receipt", {}).get("net_usage") or estimate.gas_limit),
            effective_gas_price=0, network_fee_native=actual_fee,
        )

    async def _wait(self, txid: str, estimate: NativeTransferEstimate, destination: str,
                    amount_sun: int, timeout_seconds: int = 180) -> NativeTransferResult | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            result = await self._solidified(txid, estimate, destination, amount_sun)
            if result is not None:
                return result
            await asyncio.sleep(3)
        return None

    async def broadcast_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate, *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        if str(asset).upper() != "TRX" or estimate.asset != "TRX":
            raise GasNetworkError("The saved quote is not a TRX purchase.")
        network = self._network()
        if not network["testnet"] and not bool(get_settings().GAS_TRON_MAINNET_BROADCAST_ENABLED):
            raise GasNetworkError("TRON Mainnet broadcasts are locked. No real transaction was sent.", definitive_failure=True)
        target = self.validate_destination(destination)
        key = self._private_key()
        sender = validate_non_evm_wallet("tron", key)
        if sender != estimate.wallet_address or target != estimate.destination_address:
            raise GasNetworkError("The TRON wallet or destination changed after this quote was created.")
        amount_sun = int(Decimal(str(native_amount)) * SUN)
        account, resources, params = await self._account(sender)
        if not account.get("address"):
            raise GasNetworkError("The TRON Gas hot wallet is not activated.")
        tx = await self._build(sender, target, amount_sun)
        bandwidth = self._bandwidth(str(tx["raw_data_hex"]))
        net_available = max(0, int(resources.get("NetLimit") or 0) - int(resources.get("NetUsed") or 0))
        free_available = max(0, int(resources.get("freeNetLimit") or 0) - int(resources.get("freeNetUsed") or 0))
        recipient, _, _ = await self._account(target)
        if not recipient.get("address"):
            if "getCreateNewAccountFeeInSystemContract" not in params:
                raise GasNetworkError("TRON RPC did not return the account-creation fee.")
            fee = int(params["getCreateNewAccountFeeInSystemContract"])
            if net_available < bandwidth:
                if "getCreateAccountFee" not in params:
                    raise GasNetworkError("TRON RPC did not return the account bandwidth fallback fee.")
                fee += int(params["getCreateAccountFee"])
        elif net_available >= bandwidth or free_available >= bandwidth:
            fee = 0
        else:
            fee = bandwidth * int(params.get("getTransactionFee") or 0)
        fee = int((Decimal(fee) * Decimal("1.20")).to_integral_value(rounding=ROUND_CEILING))
        if bandwidth > estimate.gas_limit or fee > estimate.max_fee_per_gas:
            raise GasNetworkError("TRON bandwidth or fees changed beyond the confirmed quote. Request a new quote.")
        if int(account.get("balance") or 0) < amount_sun + fee:
            raise GasNetworkError("The TRON Gas hot-wallet balance no longer covers this quote.")
        signed = self._sign(tx, key)
        encrypted = self._fernet().encrypt(json.dumps(signed, separators=(",", ":")).encode()).decode()
        txid = str(signed["txID"])
        await persist_before_broadcast(txid, encrypted)
        try:
            result = await self._post("/wallet/broadcasttransaction", signed)
            if result.get("result") is not True and str(result.get("txid") or "").lower() != txid.lower():
                # A negative/ambiguous broadcast response is not a safe refund signal.
                raise GasNetworkError("TRON broadcast outcome is uncertain; the saved transaction remains under reconciliation.")
        except GasNetworkError:
            # The persisted txID is authoritative. Never create a replacement here.
            pass
        confirmed = await self._wait(txid, estimate, target, amount_sun)
        if confirmed is None:
            raise GasNetworkError("TRX was submitted or may have been submitted and is awaiting solidification. The reservation remains held.")
        return confirmed

    def _validate_saved_signed(
        self, signed: dict[str, Any], tx_hash: str, estimate: NativeTransferEstimate,
        destination: str, amount_sun: int,
    ) -> None:
        try:
            txid = str(signed.get("txID") or "")
            raw_hex = str(signed.get("raw_data_hex") or "")
            if txid.lower() != str(tx_hash).lower():
                raise ValueError("transaction ID mismatch")
            if hashlib.sha256(bytes.fromhex(raw_hex)).hexdigest().lower() != txid.lower():
                raise ValueError("raw transaction hash mismatch")
            signatures = signed.get("signature") or []
            if len(signatures) != 1 or len(str(signatures[0])) != 130:
                raise ValueError("invalid signature")
            signature = str(signatures[0])
            recovery = int(signature[128:130], 16)
            if recovery not in (0, 1):
                raise ValueError("invalid recovery id")
            recovered = Account._recover_hash(
                bytes.fromhex(txid),
                signature="0x" + signature[:128] + f"{recovery + 27:02x}",
            )
            if recovered.lower() != str(estimate.wallet_address).lower():
                raise ValueError("signer mismatch")
            contracts = ((signed.get("raw_data") or {}).get("contract") or [])
            if len(contracts) != 1 or contracts[0].get("type") != "TransferContract":
                raise ValueError("unexpected contract")
            value = ((contracts[0].get("parameter") or {}).get("value") or {})
            if (
                _hex_address(value.get("owner_address", "")) != _address_payload(estimate.wallet_address).hex()
                or _hex_address(value.get("to_address", "")) != _address_payload(destination).hex()
                or int(value.get("amount") or 0) != int(amount_sun)
            ):
                raise ValueError("transfer payload mismatch")
        except Exception as exc:
            raise GasNetworkError("The saved TRON transaction does not match its signed Gas quote.", manual_review=True) from exc

    async def reconcile_saved_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        tx_hash: str, encrypted_signed_tx: str, estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset).upper() != "TRX" or estimate.asset != "TRX":
            raise GasNetworkError("The saved quote is not a TRX purchase.")
        try:
            signed = json.loads(self._fernet().decrypt(str(encrypted_signed_tx).encode()).decode())
        except (InvalidToken, ValueError, TypeError) as exc:
            raise GasNetworkError("The saved signed TRON transaction could not be authenticated.", manual_review=True) from exc
        txid = str(signed.get("txID") or "")
        target = self.validate_destination(destination)
        amount_sun = int(Decimal(str(native_amount)) * SUN)
        self._validate_saved_signed(signed, tx_hash, estimate, target, amount_sun)
        result = await self._solidified(txid, estimate, target, amount_sun)
        if result is not None:
            return result
        # Exact signed bytes only: no replacement transaction is ever constructed.
        await self._post("/wallet/broadcasttransaction", signed)
        return None


tron_native_gas_adapter = TronNativeGasAdapter()
