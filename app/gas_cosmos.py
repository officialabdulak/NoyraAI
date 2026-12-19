"""Cosmos Hub Theta Testnet probe and offline transaction primitives.

This module deliberately does not broadcast transactions or enable purchases.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any

import httpx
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

TESTNET_RPC = "https://rpc.sentry-01.theta-testnet.polypore.xyz"
TESTNET_CHAIN_ID = "theta-testnet-001"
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
    """Build and sign a Cosmos SDK SIGN_MODE_DIRECT MsgSend for Theta Testnet.

    Account number, sequence, gas and fee must come from fresh chain/simulation
    data supplied by the caller. This function never submits or broadcasts.
    """
    if chain_id != TESTNET_CHAIN_ID:
        raise ValueError("Cosmos signing is restricted to the configured Theta Testnet.")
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
        raise RuntimeError(f"Cosmos Hub Testnet probe failed: {type(exc).__name__}") from exc
