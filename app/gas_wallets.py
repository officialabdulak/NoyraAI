from __future__ import annotations

import hashlib
import re
from typing import Any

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
    leading = len(data) - len(data.lstrip(b"\\x00"))
    return "1" * leading + (encoded or ("" if leading else "1"))


def _tron_address(private_key: str) -> str:
    account = Account.from_key(private_key)
    public_key = account._key_obj.public_key.to_bytes()
    payload = b"\\x41" + Web3.keccak(public_key)[-20:]
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return _base58(payload + checksum)


_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_polymod(values: list[int]) -> int:
    generators = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)
    chk = 1
    for value in values:
        top = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ value
        for index, generator in enumerate(generators):
            if (top >> index) & 1:
                chk ^= generator
    return chk


def _convert_bits(data: bytes, from_bits: int, to_bits: int, pad: bool = True) -> list[int]:
    accumulator = 0
    bits = 0
    result: list[int] = []
    max_value = (1 << to_bits) - 1
    for value in data:
        if value < 0 or value >> from_bits:
            raise GasWalletValidationError("Could not encode the derived wallet address.")
        accumulator = (accumulator << from_bits) | value
        bits += from_bits
        while bits >= to_bits:
            bits -= to_bits
            result.append((accumulator >> bits) & max_value)
    if pad:
        if bits:
            result.append((accumulator << (to_bits - bits)) & max_value)
    elif bits >= from_bits or ((accumulator << (to_bits - bits)) & max_value):
        raise GasWalletValidationError("Could not encode the derived wallet address.")
    return result


def _bech32(prefix: str, payload: bytes) -> str:
    data = _convert_bits(payload, 8, 5)
    expanded = [ord(char) >> 5 for char in prefix] + [0] + [ord(char) & 31 for char in prefix]
    polymod = _bech32_polymod(expanded + data + [0] * 6) ^ 1
    checksum = [(polymod >> (5 * (5 - index))) & 31 for index in range(6)]
    return prefix + "1" + "".join(_BECH32_CHARSET[item] for item in data + checksum)


def validate_non_evm_wallet(network: str, private_key: str) -> str:
    """Validate a raw 32-byte seed/private key and derive its public address.

    Ed25519 networks accept a 32-byte seed (64 hex chars). TRON and SEI
    accept a secp256k1 private key (64 hex chars). No mnemonic is accepted.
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
            return "0x" + hashlib.blake2b(b"\\x00" + public_key, digest_size=32).hexdigest()
        if key == "aptos":
            return "0x" + hashlib.sha3_256(public_key + b"\\x00").hexdigest()
        return public_key.hex()
    if key in {"tron", "sei"}:
        try:
            account = Account.from_key(seed)
            compressed = account._key_obj.public_key.to_compressed_bytes()
        except Exception as exc:
            raise GasWalletValidationError("That secp256k1 private key is invalid.") from exc
        if key == "tron":
            return _tron_address(seed.hex())
        digest = hashlib.sha256(compressed).digest()
        address = hashlib.new("ripemd160", digest).digest()
        return _bech32("sei", address)
    raise GasWalletValidationError("Unsupported non-EVM network.")
