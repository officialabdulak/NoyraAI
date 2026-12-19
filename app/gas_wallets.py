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




def _base58_decode(value: str) -> bytes:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in value:
        if char not in alphabet:
            raise GasWalletValidationError("That NEAR private key has invalid Base58 characters.")
        number = number * 58 + alphabet.index(char)
    decoded = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * (len(value) - len(value.lstrip("1"))) + decoded


def _base58_encode(data: bytes) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = int.from_bytes(data, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    leading = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading + (encoded or ("" if leading else "1"))


def _near_keypair(private_key: str) -> Keypair:
    """Accept NEAR's ed25519:Base58 full-access key or a raw hex seed/key."""
    raw = str(private_key or "").strip()
    try:
        if raw.lower().startswith("ed25519:"):
            secret = _base58_decode(raw.split(":", 1)[1])
            if len(secret) != 64:
                raise GasWalletValidationError("A NEAR ed25519 private key must decode to 64 bytes.")
            pair = Keypair.from_bytes(secret)
            seed_pair = Keypair.from_seed(secret[:32])
            if bytes(seed_pair.pubkey()) != bytes(pair.pubkey()):
                raise GasWalletValidationError("The NEAR private key contains a mismatched public key.")
            return pair
        hex_value = raw[2:] if raw.lower().startswith("0x") else raw
        if re.fullmatch(r"[0-9a-fA-F]{128}", hex_value):
            secret = bytes.fromhex(hex_value)
            pair = Keypair.from_bytes(secret)
            seed_pair = Keypair.from_seed(secret[:32])
            if bytes(seed_pair.pubkey()) != bytes(pair.pubkey()):
                raise GasWalletValidationError("The NEAR private key contains a mismatched public key.")
            return pair
        return Keypair.from_seed(_hex_seed(raw))
    except GasWalletValidationError:
        raise
    except Exception as exc:
        raise GasWalletValidationError("That NEAR Ed25519 private key is invalid.") from exc




def _bech32_polymod(values: list[int]) -> int:
    generators = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    checksum = 1
    for value in values:
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index, generator in enumerate(generators):
            if (top >> index) & 1:
                checksum ^= generator
    return checksum


def _convert_bits(data: bytes, from_bits: int, to_bits: int, *, pad: bool) -> list[int]:
    accumulator = 0
    bits = 0
    result: list[int] = []
    maximum = (1 << to_bits) - 1
    for value in data:
        if value < 0 or value >> from_bits:
            raise GasWalletValidationError("Invalid Bech32 address data.")
        accumulator = (accumulator << from_bits) | value
        bits += from_bits
        while bits >= to_bits:
            bits -= to_bits
            result.append((accumulator >> bits) & maximum)
    if pad:
        if bits:
            result.append((accumulator << (to_bits - bits)) & maximum)
    elif bits >= from_bits or ((accumulator << (to_bits - bits)) & maximum):
        raise GasWalletValidationError("Invalid Bech32 address padding.")
    return result

def _bech32_decode(value: str) -> tuple[str, bytes]:
    alphabet = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    address = str(value or "").strip()
    if not address or len(address) > 120 or (address.lower() != address and address.upper() != address):
        raise GasWalletValidationError("That Bech32 address has invalid casing or length.")
    address = address.lower()
    separator = address.rfind("1")
    if separator < 1 or separator + 7 > len(address):
        raise GasWalletValidationError("That Bech32 address is malformed.")
    hrp = address[:separator]
    try:
        data = [alphabet.index(char) for char in address[separator + 1:]]
    except ValueError as exc:
        raise GasWalletValidationError("That Bech32 address contains invalid characters.") from exc
    expanded = [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]
    if _bech32_polymod(expanded + data) != 1:
        raise GasWalletValidationError("That Bech32 address checksum is invalid.")
    return hrp, bytes(_convert_bits(bytes(data[:-6]), 5, 8, pad=False))


def validate_cardano_destination(destination: str) -> str:
    hrp, payload = _bech32_decode(destination)
    if hrp != "addr_test" or len(payload) not in {29, 57} or payload[0] >> 4 not in {0, 2, 4, 6} or payload[0] & 0x0F != 0:
        raise GasWalletValidationError("Enter a valid Cardano Preprod address.")
    return str(destination).strip().lower()

def validate_non_evm_wallet(network: str, private_key: str) -> str:
    """Validate supported chain keys and derive their public address/key.

    SUI and Aptos accept a 32-byte Ed25519 seed (64 hex chars). NEAR accepts
    that seed, a 64-byte hex secret key, or Meteor/NEAR's ed25519:Base58 key.
    TRON accepts a secp256k1 private key (64 hex chars).
    """
    key = str(network or "").strip().lower()
    if key == "near":
        pair = _near_keypair(private_key)
        return "ed25519:" + _base58_encode(bytes(pair.pubkey()))
    if key in {"sui", "aptos"}:
        seed = _hex_seed(private_key)
        try:
            pair = Keypair.from_seed(seed)
            public_key = bytes(pair.pubkey())
        except Exception as exc:
            raise GasWalletValidationError("That Ed25519 private seed is invalid.") from exc
        if key == "sui":
            return "0x" + hashlib.blake2b(b"\x00" + public_key, digest_size=32).hexdigest()
        return "0x" + hashlib.sha3_256(public_key + b"\x00").hexdigest()
    if key == "tron":
        seed = _hex_seed(private_key)
        try:
            Account.from_key(seed)
        except Exception as exc:
            raise GasWalletValidationError("That secp256k1 private key is invalid.") from exc
        return _tron_address(seed.hex())
    raise GasWalletValidationError("Unsupported non-EVM network.")
