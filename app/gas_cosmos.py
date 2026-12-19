"""Cosmos Hub Provider Testnet probe and offline transaction primitives.

This module deliberately does not broadcast transactions or enable purchases.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

import httpx
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.gas_wallets import (
    GasWalletValidationError,
    _cosmos_address,
    _hex_seed,
    validate_non_evm_destination,
)
from app.config import get_settings
from app.gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult

TESTNET_RPC = "https://rpc.provider-sentry-01.hub-testnet.polypore.xyz"
TESTNET_REST = "https://rest.provider-sentry-01.hub-testnet.polypore.xyz"
TESTNET_EXPLORER = "https://www.mintscan.io/ics-testnet-provider/txs"
TESTNET_CHAIN_ID = "provider"
MAINNET_BROADCAST_PERMITTED = False
TESTNET_BROADCAST_ENABLED = False
USER_PURCHASES_ENABLED = False
_SECP256K1_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def _varint(value: int) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Protobuf integer fields must be non-negative integers.")
    encoded = bytearray()
    while value > 0x7F:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _pb_varint(field_number: int, value: int) -> bytes:
    return _varint(field_number << 3) + _varint(value)


def _pb_bytes(field_number: int, value: bytes) -> bytes:
    return _varint((field_number << 3) | 2) + _varint(len(value)) + value


def _pb_string(field_number: int, value: str) -> bytes:
    return _pb_bytes(field_number, value.encode("utf-8"))


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive integer.") from exc
    if parsed <= 0 or str(parsed) != str(value).strip():
        raise ValueError(f"{field} must be a positive integer.")
    return parsed


def _nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a non-negative integer.") from exc
    if parsed < 0 or str(parsed) != str(value).strip():
        raise ValueError(f"{field} must be a non-negative integer.")
    return parsed


def _coin(denom: str, amount: int) -> bytes:
    if not denom or not denom.isascii() or any(ch.isspace() for ch in denom):
        raise ValueError("A valid Cosmos denomination is required.")
    return _pb_string(1, denom) + _pb_string(2, str(amount))


def _cosmos_signing_key(private_key: str):
    seed = _hex_seed(private_key)
    scalar = int.from_bytes(seed, "big")
    if not 1 <= scalar < _SECP256K1_ORDER:
        raise GasWalletValidationError("That Cosmos secp256k1 private key is invalid.")
    return ec.derive_private_key(scalar, ec.SECP256K1())


def build_signed_testnet_transfer(
    *,
    private_key: str,
    destination: str,
    amount: int,
    denom: str,
    fee_amount: int,
    gas_limit: int,
    sequence: int,
    account_number: int,
    chain_id: str,
    memo: str = "",
) -> dict[str, Any]:
    """Build and sign a Cosmos SDK SIGN_MODE_DIRECT MsgSend for Provider Testnet.

    Account number, sequence, gas and fee must come from fresh chain/simulation
    data supplied by the caller. This function never submits or broadcasts.
    """
    if chain_id != TESTNET_CHAIN_ID:
        raise ValueError("Cosmos signing is restricted to the configured Provider Testnet.")
    amount = _positive_int(amount, "amount")
    fee_amount = _positive_int(fee_amount, "fee_amount")
    gas_limit = _positive_int(gas_limit, "gas_limit")
    sequence = _nonnegative_int(sequence, "sequence")
    account_number = _nonnegative_int(account_number, "account_number")
    destination = validate_non_evm_destination("atom", destination)
    key = _cosmos_signing_key(private_key)
    public_key = key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint)
    sender = _cosmos_address(private_key, "cosmos")

    msg_send = (
        _pb_string(1, sender)
        + _pb_string(2, destination)
        + _pb_bytes(3, _coin(denom, amount))
    )
    message_any = _pb_string(1, "/cosmos.bank.v1beta1.MsgSend") + _pb_bytes(2, msg_send)
    body = _pb_bytes(1, message_any) + (_pb_string(2, memo) if memo else b"")

    public_key_any = (
        _pb_string(1, "/cosmos.crypto.secp256k1.PubKey")
        + _pb_bytes(2, _pb_bytes(1, public_key))
    )
    mode_info_single = _pb_varint(1, 1)  # SIGN_MODE_DIRECT
    mode_info = _pb_bytes(1, mode_info_single)
    signer_info = (
        _pb_bytes(1, public_key_any)
        + _pb_bytes(2, mode_info)
        + _pb_varint(3, sequence)
    )
    fee = _pb_bytes(1, _coin(denom, fee_amount)) + _pb_varint(2, gas_limit)
    auth_info = _pb_bytes(1, signer_info) + _pb_bytes(2, fee)

    sign_doc = (
        _pb_bytes(1, body)
        + _pb_bytes(2, auth_info)
        + _pb_string(3, chain_id)
        + _pb_varint(4, account_number)
    )
    der_signature = key.sign(sign_doc, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_signature)
    if s > _SECP256K1_ORDER // 2:
        s = _SECP256K1_ORDER - s
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    tx_raw = _pb_bytes(1, body) + _pb_bytes(2, auth_info) + _pb_bytes(3, signature)

    return {
        "chain_id": chain_id,
        "sender": sender,
        "destination": destination,
        "public_key": public_key.hex(),
        "body_bytes": base64.b64encode(body).decode("ascii"),
        "auth_info_bytes": base64.b64encode(auth_info).decode("ascii"),
        "sign_doc_bytes": base64.b64encode(sign_doc).decode("ascii"),
        "signature": signature.hex(),
        "tx_bytes": base64.b64encode(tx_raw).decode("ascii"),
        "broadcasted": False,
        "user_purchases_enabled": False,
    }


class CosmosHubNativeGasAdapter:
    """Cosmos Hub Provider Testnet adapter with local signing and hash reconciliation.

    The caller must provide a live gas price from an approved chain configuration.
    Mainnet signing/broadcast remains hard-disabled. Testnet broadcast is allowed only
    when the app is explicitly in testnet-only mode and the caller persists first.
    """

    def _environment(self) -> str:
        return "testnet" if bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY) else "mainnet"

    def _private_key(self, environment: str) -> str:
        if environment != "testnet":
            raise GasNetworkError("Cosmos Hub Mainnet signing is disabled.")
        try:
            wallets = json.loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
            key = str(wallets.get("atom:testnet") or "").strip()
        except (TypeError, ValueError, AttributeError) as exc:
            raise GasNetworkError("The encrypted Cosmos wallet settings are invalid.") from exc
        if not key or key == "0":
            raise GasNetworkError("The Cosmos Hub Provider Testnet Gas wallet is not configured.")
        try:
            validate_non_evm_destination("atom", _cosmos_address(key, "cosmos"))
            _cosmos_signing_key(key)
        except Exception as exc:
            raise GasNetworkError("The configured Cosmos Hub Testnet wallet key is invalid.") from exc
        return key.removeprefix("0x").lower()

    def derived_address(self, environment: str | None = None) -> str:
        env = environment or self._environment()
        return _cosmos_address(self._private_key(env), "cosmos")

    def validate_destination(self, destination: str) -> str:
        try:
            return validate_non_evm_destination("atom", destination)
        except Exception as exc:
            raise GasNetworkError("Enter a valid Cosmos Hub address (cosmos1...).") from exc

    def _fernet(self) -> Fernet:
        value = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
        if not value:
            raise GasNetworkError("The wallet encryption key is not configured.")
        try:
            return Fernet(value.encode())
        except Exception as exc:
            raise GasNetworkError("The wallet encryption key is invalid.") from exc

    def _encrypt_bundle(self, tx_bytes: bytes, tx_hash: str) -> str:
        payload = json.dumps({
            "tx": base64.b64encode(tx_bytes).decode("ascii"),
            "hash": tx_hash,
            "chain_id": TESTNET_CHAIN_ID,
        }, separators=(",", ":")).encode()
        return self._fernet().encrypt(payload).decode("ascii")

    def _decrypt_bundle(self, encrypted: str) -> tuple[bytes, str]:
        try:
            payload = json.loads(self._fernet().decrypt(str(encrypted).encode()).decode())
            tx_bytes = base64.b64decode(payload["tx"], validate=True)
            tx_hash = str(payload["hash"])
            if payload.get("chain_id") != TESTNET_CHAIN_ID or cosmos_tx_hash(tx_bytes) != tx_hash:
                raise ValueError("saved transaction identity mismatch")
            return tx_bytes, tx_hash
        except Exception as exc:
            raise GasNetworkError("The saved Cosmos signed transaction could not be authenticated.", manual_review=True) from exc

    async def _request(self, method: str, path: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = TESTNET_REST + path
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=7.0)) as client:
                response = await client.request(method, url, json=body)
                response.raise_for_status()
                result = response.json()
        except Exception as exc:
            raise GasNetworkError("Could not reach the Cosmos Hub Provider Testnet REST endpoint.") from exc
        if not isinstance(result, dict):
            raise GasNetworkError("Cosmos Hub returned an invalid response.", manual_review=True)
        return result

    async def _require_testnet(self) -> dict[str, Any]:
        if self._environment() != "testnet":
            raise GasNetworkError("Cosmos Hub Mainnet operations are disabled.", definitive_failure=True)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
                response = await client.get(f"{TESTNET_RPC}/status")
                response.raise_for_status()
                result = response.json()["result"]
                chain = str(result["node_info"]["network"])
                height = int(result["sync_info"]["latest_block_height"])
        except Exception as exc:
            raise GasNetworkError("Could not verify Cosmos Hub Testnet identity.") from exc
        if chain != TESTNET_CHAIN_ID or height <= 0:
            raise GasNetworkError("The Cosmos RPC is not the expected Provider Testnet.", manual_review=True)
        return {"chain_id": chain, "height": height}

    async def account_context(self, address: str) -> dict[str, int]:
        await self._require_testnet()
        result = await self._request("GET", f"/cosmos/auth/v1beta1/accounts/{address}")
        account = result.get("account") or {}
        # BaseAccount may be wrapped in an Any/vesting account.
        for _ in range(4):
            if "account_number" in account and "sequence" in account:
                break
            account = account.get("base_account") or account.get("base_vesting_account") or {}
        try:
            account_number = _nonnegative_int(account["account_number"], "account number")
            sequence = _nonnegative_int(account["sequence"], "account sequence")
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Cosmos Hub returned invalid account-number or sequence data.", manual_review=True) from exc
        return {"account_number": account_number, "sequence": sequence}

    async def native_balance(self, address: str, denom: str = "uatom") -> int:
        await self._require_testnet()
        result = await self._request("GET", f"/cosmos/bank/v1beta1/balances/{address}")
        balances = result.get("balances") or []
        for coin in balances:
            if str(coin.get("denom")) == denom:
                try:
                    return _nonnegative_int(coin["amount"], "native balance")
                except ValueError as exc:
                    raise GasNetworkError("Cosmos Hub returned an invalid native balance.", manual_review=True) from exc
        return 0

    async def _simulate(self, signed_tx_bytes: bytes) -> int:
        result = await self._request("POST", "/cosmos/tx/v1beta1/simulate", body={
            "tx_bytes": base64.b64encode(signed_tx_bytes).decode("ascii")
        })
        try:
            gas_used = _positive_int((result.get("gas_info") or {})["gas_used"], "simulated gas")
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Cosmos Hub returned no usable simulation gas result.", manual_review=True) from exc
        return gas_used

    async def estimate_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str, *, gas_price: Decimal | int | str,
        denom: str = "uatom",
    ) -> NativeTransferEstimate:
        if str(asset).upper() != "ATOM":
            raise GasNetworkError("The Cosmos Hub adapter only supports ATOM.")
        env = self._environment()
        if env != "testnet":
            raise GasNetworkError("Cosmos Hub Mainnet quotes are disabled.", definitive_failure=True)
        await self._require_testnet()
        target = self.validate_destination(destination)
        sender_key = self._private_key(env)
        sender = _cosmos_address(sender_key, "cosmos")
        if target == sender:
            raise GasNetworkError("The destination cannot be the Gas hot wallet.")
        amount = Decimal(str(native_amount))
        price_usd = Decimal(str(market_price_usd))
        unit_price = Decimal(str(gas_price))
        if not amount.is_finite() or amount <= 0 or not price_usd.is_finite() or price_usd <= 0 or not unit_price.is_finite() or unit_price <= 0:
            raise GasNetworkError("The ATOM amount, market price or configured gas price is invalid.")
        amount_micro = amount * Decimal(1_000_000)
        if amount_micro != amount_micro.to_integral_value():
            raise GasNetworkError("The ATOM amount must not exceed 6 decimal places.")
        amount_int = int(amount_micro)
        context = await self.account_context(sender)
        # Simulate a safely padded gas limit. The simulation endpoint reports actual
        # gas consumption; the final quote applies a 30% buffer to that result.
        provisional_gas = 500_000
        provisional_fee = max(1, int(Decimal(provisional_gas) * unit_price))
        simulated_tx = build_signed_testnet_transfer(
            private_key=sender_key, destination=target, amount=amount_int, denom=denom,
            fee_amount=provisional_fee, gas_limit=provisional_gas,
            sequence=context["sequence"], account_number=context["account_number"],
            chain_id=TESTNET_CHAIN_ID,
        )
        gas_used = await self._simulate(base64.b64decode(simulated_tx["tx_bytes"]))
        gas_limit = int((Decimal(gas_used) * Decimal("1.30")).to_integral_value(rounding=ROUND_CEILING))
        fee_amount = int((Decimal(gas_limit) * unit_price).to_integral_value(rounding=ROUND_CEILING))
        if gas_limit <= 0 or fee_amount <= 0 or gas_limit > provisional_gas:
            raise GasNetworkError("The Cosmos simulation exceeded the safe quote envelope. Request a fresh quote.")
        balance = await self.native_balance(sender, denom)
        if balance < amount_int + fee_amount:
            raise GasNetworkError("The Cosmos Hub Testnet Gas wallet lacks enough ATOM for the transfer and fee reserve.")
        fee_native = Decimal(fee_amount) / Decimal(1_000_000)
        network = "Cosmos Hub Theta Testnet"
        return NativeTransferEstimate(
            asset="ATOM", network=network, chain_id=TESTNET_CHAIN_ID, explorer_url=TESTNET_EXPLORER,
            wallet_address=sender, destination_address=target, gas_limit=gas_limit,
            max_fee_per_gas=int((unit_price * Decimal(1_000_000)).to_integral_value(rounding=ROUND_CEILING)),
            network_fee_native=fee_native,
            network_fee_usd=(fee_native * price_usd).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING),
        )

    async def _fetch_tx(self, tx_hash: str) -> dict[str, Any] | None:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
                response = await client.get(f"{TESTNET_REST}/cosmos/tx/v1beta1/txs/{tx_hash}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            raise GasNetworkError("Could not query the saved Cosmos transaction.") from exc
        if not isinstance(result, dict):
            raise GasNetworkError("Cosmos returned an invalid transaction response.", manual_review=True)
        return result

    async def _wait_for_finality(self, tx_hash: str, estimate: NativeTransferEstimate,
                                 amount: int, denom: str, timeout_seconds: int = 90) -> NativeTransferResult | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            result = await self._fetch_tx(tx_hash)
            if result:
                tx_response = result.get("tx_response") or {}
                if str(tx_response.get("txhash") or "").upper() != tx_hash.upper():
                    raise GasNetworkError("Cosmos returned a transaction with a different hash.", manual_review=True)
                if tx_response.get("height") and int(tx_response["height"]) > 0:
                    code = int(tx_response.get("code") or 0)
                    if code != 0:
                        raise GasNetworkError("The Cosmos Hub transfer failed on-chain.", definitive_failure=True)
                    gas_used = int(tx_response.get("gas_used") or 0)
                    tx = result.get("tx") or {}
                    auth_info = tx.get("auth_info") or tx.get("authInfo") or {}
                    fee = auth_info.get("fee") or {}
                    fee_coins = fee.get("amount") or []
                    actual_fee = None
                    for coin in fee_coins:
                        if str(coin.get("denom")) == denom:
                            actual_fee = _nonnegative_int(coin.get("amount"), "actual transaction fee")
                            break
                    body = tx.get("body") or tx.get("body_bytes") or {}
                    messages = body.get("messages") or []
                    if len(messages) != 1:
                        raise GasNetworkError("The committed Cosmos transaction has an unexpected message count.", manual_review=True)
                    message = messages[0]
                    if (str(message.get("from_address") or "") != estimate.wallet_address
                            or str(message.get("to_address") or "") != estimate.destination_address):
                        raise GasNetworkError("The committed Cosmos transaction does not match the quoted sender and recipient.", manual_review=True)
                    coins = message.get("amount") or []
                    if len(coins) != 1 or str(coins[0].get("denom")) != denom or _nonnegative_int(coins[0].get("amount"), "committed transfer amount") != amount:
                        raise GasNetworkError("The committed Cosmos transfer amount does not match the quote.", manual_review=True)
                    if actual_fee is None:
                        raise GasNetworkError("Cosmos did not return the committed transaction fee.", manual_review=True)
                    fee_native = Decimal(actual_fee) / Decimal(1_000_000)
                    if fee_native > estimate.network_fee_native:
                        raise GasNetworkError("The actual Cosmos fee exceeded the reserved quote.", manual_review=True,
                                              actual_network_fee_native=fee_native)
                    return NativeTransferResult(
                        tx_hash=tx_hash, explorer_url=f"{TESTNET_EXPLORER}/{tx_hash}",
                        gas_used=gas_used, effective_gas_price=int(estimate.max_fee_per_gas),
                        network_fee_native=fee_native,
                    )
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(3)

    async def broadcast_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate, *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
        denom: str = "uatom",
    ) -> NativeTransferResult:
        if str(asset).upper() != "ATOM" or estimate.asset != "ATOM":
            raise GasNetworkError("The saved quote is not a Cosmos Hub purchase.")
        if self._environment() != "testnet" or not TESTNET_BROADCAST_ENABLED:
            raise GasNetworkError("Cosmos Hub broadcasting is currently disabled. No transaction was sent.", definitive_failure=True)
        await self._require_testnet()
        target = self.validate_destination(destination)
        key = self._private_key("testnet")
        sender = _cosmos_address(key, "cosmos")
        if sender != estimate.wallet_address or target != estimate.destination_address:
            raise GasNetworkError("The Cosmos wallet or destination changed after the quote.")
        amount = Decimal(str(native_amount)) * Decimal(1_000_000)
        if amount != amount.to_integral_value():
            raise GasNetworkError("The ATOM amount must not exceed 6 decimal places.")
        amount_int = int(amount)
        context = await self.account_context(sender)
        balance = await self.native_balance(sender, denom)
        fee_int = int(estimate.network_fee_native * Decimal(1_000_000))
        if balance < amount_int + fee_int:
            raise GasNetworkError("The Cosmos Hub Testnet wallet balance changed below the confirmed quote.")
        tx = build_signed_testnet_transfer(
            private_key=key, destination=target, amount=amount_int, denom=denom,
            fee_amount=fee_int, gas_limit=int(estimate.gas_limit),
            sequence=context["sequence"], account_number=context["account_number"],
            chain_id=TESTNET_CHAIN_ID,
        )
        tx_bytes = base64.b64decode(tx["tx_bytes"], validate=True)
        tx_hash = cosmos_tx_hash(tx_bytes)
        await persist_before_broadcast(tx_hash, self._encrypt_bundle(tx_bytes, tx_hash))
        result = await self._request("POST", "/cosmos/tx/v1beta1/txs", body={
            "tx_bytes": base64.b64encode(tx_bytes).decode("ascii"),
            "mode": "BROADCAST_MODE_SYNC",
        })
        tx_response = result.get("tx_response") or {}
        if str(tx_response.get("txhash") or "").upper() != tx_hash:
            raise GasNetworkError("Cosmos acknowledged a different transaction hash.", manual_review=True)
        if int(tx_response.get("code") or 0) != 0:
            raise GasNetworkError("Cosmos Hub rejected the transaction before it was accepted.", definitive_failure=True)
        confirmed = await self._wait_for_finality(tx_hash, estimate, amount_int, denom)
        if confirmed is None:
            raise GasNetworkError("ATOM was submitted and is awaiting finality. The reservation remains held.")
        return confirmed

    async def reconcile_saved_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        tx_hash: str, encrypted_signed_tx: str, estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset).upper() != "ATOM" or estimate.asset != "ATOM":
            raise GasNetworkError("The saved quote is not a Cosmos Hub purchase.")
        tx_bytes, saved_hash = self._decrypt_bundle(encrypted_signed_tx)
        if saved_hash.upper() != str(tx_hash).upper() or cosmos_tx_hash(tx_bytes) != saved_hash:
            raise GasNetworkError("The saved Cosmos transaction does not match its order hash.", manual_review=True)
        if self._environment() != "testnet":
            return None
        return await self._wait_for_finality(saved_hash, estimate, int(Decimal(str(native_amount)) * 1_000_000), "uatom", timeout_seconds=8)


def cosmos_tx_hash(tx_bytes: bytes) -> str:
    return hashlib.sha256(tx_bytes).hexdigest().upper()


cosmos_hub_native_gas_adapter = CosmosHubNativeGasAdapter()


async def probe_testnet(*, client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=12.0) as client:
            response = await client.get(f"{TESTNET_RPC}/status")
            response.raise_for_status()
            payload = response.json()
        result = payload.get("result") or {}
        node = result.get("node_info") or {}
        sync = result.get("sync_info") or {}
        chain = str(node.get("network") or "")
        height = str(sync.get("latest_block_height") or "")
        if chain != TESTNET_CHAIN_ID or not height.isdigit() or int(height) <= 0:
            raise RuntimeError("Unexpected Cosmos Hub Testnet identity or height.")
        return {
            "chain_id": chain,
            "height": int(height),
            "reachable": True,
            "signing_enabled": False,
            "broadcast_enabled": False,
            "user_purchases_enabled": False,
        }
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Cosmos Hub Provider Testnet probe failed: {type(exc).__name__}") from exc
