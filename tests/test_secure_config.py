from __future__ import annotations

import asyncio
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


def test_environment_bot_token_wins_over_legacy_encrypted_value(monkeypatch) -> None:
    import app.secure_config as secure_config
    from app.config import Settings

    monkeypatch.setenv("NOYRA_MASTER_KEY", "test-master-key-" + "x" * 40)
    settings = Settings(BOT_TOKEN="replacement-token", DATABASE_URL="postgresql://test")
    cipher = secure_config._cipher()
    legacy_token = secure_config._encrypt(cipher, "BOT_TOKEN", "revoked-old-token")

    class FakeConnection:
        statements = []

        async def execute(self, query, *args):
            self.statements.append(query)

        async def fetch(self, query):
            return [{"setting_key": "BOT_TOKEN", "encrypted_value": legacy_token}]

    connection = FakeConnection()

    class AcquireContext:
        async def __aenter__(self):
            return connection

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeDatabase:
        def acquire(self):
            return AcquireContext()

    monkeypatch.setattr(secure_config, "get_settings", lambda: settings)
    monkeypatch.setattr(secure_config, "pool", lambda: FakeDatabase())

    asyncio.run(secure_config.load_encrypted_settings())

    assert settings.BOT_TOKEN == "replacement-token"
    assert any("DELETE FROM noyra_runtime_config WHERE setting_key='BOT_TOKEN'" in q for q in connection.statements)


def test_placeholder_bot_token_uses_legacy_value_during_migration(monkeypatch) -> None:
    import app.secure_config as secure_config
    from app.config import Settings

    monkeypatch.setenv("NOYRA_MASTER_KEY", "test-master-key-" + "x" * 40)
    settings = Settings(BOT_TOKEN="0", DATABASE_URL="postgresql://test")
    cipher = secure_config._cipher()
    legacy_token = secure_config._encrypt(cipher, "BOT_TOKEN", "still-valid-legacy-token")

    class FakeConnection:
        statements = []

        async def execute(self, query, *args):
            self.statements.append(query)

        async def fetch(self, query):
            return [{"setting_key": "BOT_TOKEN", "encrypted_value": legacy_token}]

    connection = FakeConnection()

    class AcquireContext:
        async def __aenter__(self):
            return connection

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeDatabase:
        def acquire(self):
            return AcquireContext()

    monkeypatch.setattr(secure_config, "get_settings", lambda: settings)
    monkeypatch.setattr(secure_config, "pool", lambda: FakeDatabase())

    asyncio.run(secure_config.load_encrypted_settings())

    assert settings.BOT_TOKEN == "still-valid-legacy-token"
    assert not any("DELETE FROM noyra_runtime_config WHERE setting_key='BOT_TOKEN'" in q for q in connection.statements)
