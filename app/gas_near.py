"""NEAR Testnet primitives. Broadcast remains disabled until adapter integration is complete."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import httpx
import struct
from dataclasses import dataclass

from solders.keypair import Keypair

from .gas_wallets import _base58_decode, _base58_encode, _near_keypair, validate_near_destination

TESTNET_RPC = "https://rpc.testnet.near.org"
MAINNET_BROADCAST_PERMITTED = False
YOCTO_PER_NEAR = 10**24


def _borsh_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) > 64:
        raise ValueError("NEAR account ID exceeds the protocol length limit.")
    return struct.pack("<I", len(raw)) + raw


def build_transfer_transaction(
    *,
    signer_id: str,
    receiver_id: str,
    public_key: bytes,
    nonce: int,
    block_hash: str,
    amount_yocto: int,
) -> bytes:
    """Build the canonical NEAR TransactionV0 Borsh bytes for one Transfer action."""
    signer = validate_near_destination(signer_id)
    receiver = validate_near_destination(receiver_id)
    if len(public_key) != 32:
        raise ValueError("NEAR Ed25519 public key must be exactly 32 bytes.")
    if isinstance(nonce, bool) or int(nonce) <= 0 or int(nonce) >= 2**64:
        raise ValueError("NEAR access-key nonce is outside the supported u64 range.")
    if isinstance(amount_yocto, bool) or int(amount_yocto) <= 0 or int(amount_yocto) >= 2**128:
        raise ValueError("NEAR transfer amount is outside the supported u128 range.")
    try:
        block = _base58_decode(str(block_hash))
    except Exception as exc:
        raise ValueError("NEAR recent block hash is invalid Base58.") from exc
    if len(block) != 32:
        raise ValueError("NEAR recent block hash must decode to exactly 32 bytes.")

    # TransactionV0 fields follow nearcore's Borsh struct order.
    # PublicKey::ED25519 = enum variant 0; Action::Transfer = variant 3.
    return b"".join((
        _borsh_string(signer),
        b"\x00",
        public_key,
        struct.pack("<Q", int(nonce)),
        _borsh_string(receiver),
        block,
        struct.pack("<I", 1),
        b"\x03",
        int(amount_yocto).to_bytes(16, "little"),
    ))


@dataclass(frozen=True)
class SignedNearTransfer:
    transaction_bytes: bytes
    signed_bytes: bytes
    transaction_hash: str
    signed_base64: str


def sign_transfer_transaction(
    *,
    private_key: str,
    signer_id: str,
    receiver_id: str,
    nonce: int,
    block_hash: str,
    amount_yocto: int,
) -> SignedNearTransfer:
    """Sign SHA-256(Borsh(TransactionV0)); this function does not broadcast."""
    pair = _near_keypair(private_key)
    transaction = build_transfer_transaction(
        signer_id=signer_id,
        receiver_id=receiver_id,
        public_key=bytes(pair.pubkey()),
        nonce=nonce,
        block_hash=block_hash,
        amount_yocto=amount_yocto,
    )
    digest = hashlib.sha256(transaction).digest()
    signature = bytes(pair.sign_message(digest))
    if len(signature) != 64:
        raise ValueError("NEAR Ed25519 signer returned an invalid signature length.")
    signed = transaction + b"\x00" + signature
    tx_hash = _base58_encode(digest)
    return SignedNearTransfer(
        transaction_bytes=transaction,
        signed_bytes=signed,
        transaction_hash=tx_hash,
        signed_base64=base64.b64encode(signed).decode("ascii"),
    )


async def probe_testnet(*, client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=12.0) as client:
            response = await client.post(TESTNET_RPC, json={"jsonrpc": "2.0", "id": "noyra", "method": "status", "params": []})
            response.raise_for_status()
            payload = response.json()
        result = payload.get("result") or {}
        sync = result.get("sync_info") or {}
        chain = str(result.get("chain_id") or "")
        height = str(sync.get("latest_block_height") or "")
        if chain != "testnet" or not height.isdigit() or int(height) <= 0:
            raise RuntimeError("Unexpected NEAR network identity or height.")
        return {"chain_id": chain, "height": int(height), "reachable": True, "signing_enabled": False,
                "broadcast_enabled": False, "user_purchases_enabled": False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"NEAR Testnet probe failed: {type(exc).__name__}") from exc
