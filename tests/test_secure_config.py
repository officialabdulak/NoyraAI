from __future__ import annotations

import base64
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.secure_config import _decrypt, _encrypt


def _test_cipher() -> AESGCM:
    return AESGCM(os.urandom(32))


def test_encrypted_setting_round_trip() -> None:
    cipher = _test_cipher()
    encrypted = _encrypt(cipher, "DEEPSEEK_API_KEY", "secret-value")
    assert encrypted != "secret-value"
    assert _decrypt(cipher, "DEEPSEEK_API_KEY", encrypted) == "secret-value"


def test_encrypted_setting_is_bound_to_its_key_name() -> None:
    cipher = _test_cipher()
    encrypted = _encrypt(cipher, "BOT_TOKEN", "bot-token")
    with pytest.raises(Exception):
        _decrypt(cipher, "DEEPSEEK_API_KEY", encrypted)


def test_encrypted_setting_rejects_tampering() -> None:
    cipher = _test_cipher()
    encrypted = _encrypt(cipher, "BOT_TOKEN", "bot-token")
    raw = bytearray(base64.urlsafe_b64decode(encrypted.encode("ascii")))
    raw[-1] ^= 1
    tampered = base64.urlsafe_b64encode(raw).decode("ascii")
    with pytest.raises(Exception):
        _decrypt(cipher, "BOT_TOKEN", tampered)


def test_bot_token_is_environment_only() -> None:
    from app.secure_config import _EXCLUDED_KEYS

    assert "BOT_TOKEN" in _EXCLUDED_KEYS
    assert "DATABASE_URL" in _EXCLUDED_KEYS
