from __future__ import annotations

import hashlib
import re

from eth_account import Account
from solders.keypair import Keypair
from web3 import Web3


class GasWalletValidationError(ValueError):
    """A submitted non-EVM hot-wallet key could not be validated."""


def _hex_seed(value: str) -> bytes:
    raw = str(value or "").strip().lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise GasWalletValidationError("Enter a 32-byte private key as 64 hexadecimal characters.")
    return bytes.fromhex(raw)


def _base58(data: bytes) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = int.from_bytes(data, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    leading = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading + (encoded or ("" if leading else "1"))


def _tron_address(private_key: str) -> str:
    account = Account.from_key(private_key)
    public_key = account._key_obj.public_key.to_bytes()
    payload = b"\x41" + Web3.keccak(public_key)[-20:]
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return _base58(payload + checksum)




def validate_non_evm_wallet(network: str, private_key: str) -> str:
    """Validate a raw 32-byte seed/private key and derive its public address.

    Ed25519 networks accept a 32-byte seed (64 hex chars). TRON accepts a secp256k1 private key (64 hex chars).
    """
    key = str(network or "").strip().lower()
    seed = _hex_seed(private_key)
    if key in {"sui", "aptos", "near"}:
        try:
            pair = Keypair.from_seed(seed)
            public_key = bytes(pair.pubkey())
        except Exception as exc:
            raise GasWalletValidationError("That Ed25519 private seed is invalid.") from exc
        if key == "sui":
            return "0x" + hashlib.blake2b(b"\x00" + public_key, digest_size=32).hexdigest()
        if key == "aptos":
            return "0x" + hashlib.sha3_256(public_key + b"\x00").hexdigest()
        return public_key.hex()
    if key == "tron":
        try:
            account = Account.from_key(seed)
        except Exception as exc:
            raise GasWalletValidationError("That secp256k1 private key is invalid.") from exc
        if key == "tron":
            return _tron_address(seed.hex())
    raise GasWalletValidationError("Unsupported non-EVM network.")
