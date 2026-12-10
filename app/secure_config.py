from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import Settings, get_settings
from .db import pool

logger = logging.getLogger(__name__)

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS noyra_runtime_config (
    setting_key TEXT PRIMARY KEY,
    encrypted_value TEXT NOT NULL,
    encryption_version SMALLINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""

_EXCLUDED_KEYS = {"DATABASE_URL", "BOT_TOKEN", "WALLET_ENCRYPTION_KEY_PREVIOUS"}
_AAD_PREFIX = b"noyra-runtime-config:v1:"


def _cipher() -> AESGCM:
    master_key = os.environ.get("NOYRA_MASTER_KEY", "").strip()
    if len(master_key) < 32:
        raise RuntimeError(
            "NOYRA_MASTER_KEY is missing or too short. Set a high-entropy key "
            "of at least 32 characters before enabling encrypted configuration."
        )
    # Hashing a high-entropy random master key gives AES-GCM its exact 256-bit key size.
    key = hashlib.sha256(b"noyra-master-key:v1:" + master_key.encode("utf-8")).digest()
    return AESGCM(key)


def _encrypt(cipher: AESGCM, setting_key: str, value: Any) -> str:
    nonce = os.urandom(12)
    plaintext = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ciphertext = cipher.encrypt(nonce, plaintext, _AAD_PREFIX + setting_key.encode("utf-8"))
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def _decrypt(cipher: AESGCM, setting_key: str, encrypted_value: str) -> Any:
    raw = base64.urlsafe_b64decode(encrypted_value.encode("ascii"))
    if len(raw) < 13:
        raise ValueError("Encrypted configuration value is truncated.")
    plaintext = cipher.decrypt(
        raw[:12],
        raw[12:],
        _AAD_PREFIX + setting_key.encode("utf-8"),
    )
    return json.loads(plaintext.decode("utf-8"))


async def load_encrypted_settings() -> bool:
    """
    Seed missing settings from the current environment/defaults, then load the
    encrypted database values into the shared Settings instance.

    DATABASE_URL, BOT_TOKEN, and the temporary legacy wallet key are deliberately excluded: DATABASE_URL bootstraps
    the database connection, while BOT_TOKEN must remain independently replaceable
    in the process environment even if the old Telegram token has been revoked.
    NOYRA_MASTER_KEY is never persisted.
    """
    settings = get_settings()
    master_key = os.environ.get("NOYRA_MASTER_KEY", "").strip()
    if not master_key or master_key == "0":
        raise RuntimeError(
            "NOYRA_MASTER_KEY is missing or still set to placeholder 0. "
            "Set the existing Master Key in the environment before startup."
        )

    environment_bot_token = settings.BOT_TOKEN.strip()
    has_environment_bot_token = bool(environment_bot_token) and environment_bot_token != "0"

    cipher = _cipher()
    db = pool()
    async with db.acquire() as conn:
        await conn.execute(_TABLE_SQL)

        current_values = settings.model_dump(mode="json")
        for setting_key, value in current_values.items():
            if setting_key in _EXCLUDED_KEYS:
                continue
            encrypted_value = _encrypt(cipher, setting_key, value)
            await conn.execute(
                """
                INSERT INTO noyra_runtime_config(setting_key, encrypted_value)
                VALUES($1, $2)
                ON CONFLICT(setting_key) DO NOTHING
                """,
                setting_key,
                encrypted_value,
            )

        # Keep the encrypted BOT_TOKEN row as a durable recovery copy.
        # A newly supplied environment token is persisted only after Telegram
        # confirms it with getMe (see persist_bot_token), never during loading.
        rows = await conn.fetch(
            "SELECT setting_key, encrypted_value FROM noyra_runtime_config"
        )

    merged = settings.model_dump()
    for row in rows:
        setting_key = str(row["setting_key"])
        if setting_key == "BOT_TOKEN":
            if not has_environment_bot_token:
                try:
                    merged["BOT_TOKEN"] = _decrypt(
                        cipher, setting_key, str(row["encrypted_value"])
                    )
                except Exception as exc:
                    raise RuntimeError(
                        "Could not authenticate the legacy encrypted Telegram bot token."
                    ) from exc
            continue
        if setting_key in _EXCLUDED_KEYS or setting_key not in Settings.model_fields:
            continue
        try:
            merged[setting_key] = _decrypt(
                cipher,
                setting_key,
                str(row["encrypted_value"]),
            )
        except Exception as exc:
            # Fail closed. Never fall back to potentially stale env secrets when
            # a persisted value cannot be authenticated/decrypted.
            raise RuntimeError(
                f"Could not authenticate encrypted configuration setting: {setting_key}"
            ) from exc

    if not str(merged.get("BOT_TOKEN", "")).strip() or str(merged.get("BOT_TOKEN", "")).strip() == "0":
        raise RuntimeError(
            "BOT_TOKEN is missing. Set BOT_TOKEN in Railway or restore the legacy encrypted token."
        )

    try:
        validated = Settings.model_validate(merged)
    except Exception:
        # Pydantic errors can echo input values. Do not expose any setting values
        # (especially credentials) in exception text or startup logs.
        raise RuntimeError(
            "Encrypted Noyra configuration failed validation; setting values were not logged."
        ) from None
    # Preserve object identity because several modules hold the cached Settings
    # instance and services are imported before FastAPI startup.
    settings.__dict__.update(validated.__dict__)
    logger.info(
        "Central encrypted configuration loaded (%s settings); secrets were not logged.",
        len(rows),
    )
    return True


async def persist_bot_token(token: str) -> None:
    """Encrypt and persist a Telegram token after its validity has been verified."""
    normalized = str(token or "").strip()
    if not normalized or normalized == "0":
        raise ValueError("A real Telegram bot token is required.")
    cipher = _cipher()
    encrypted_value = _encrypt(cipher, "BOT_TOKEN", normalized)
    await pool().execute(
        """
        INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
        VALUES('BOT_TOKEN', $1, NOW())
        ON CONFLICT(setting_key) DO UPDATE
        SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()
        """,
        encrypted_value,
    )
    logger.info("Verified Telegram bot token encrypted backup updated; token was not logged.")


async def set_encrypted_setting(setting_key: str, value: Any) -> None:
    """Persist a registered application setting using authenticated encryption."""
    if setting_key not in Settings.model_fields or setting_key in _EXCLUDED_KEYS:
        raise ValueError("Unknown or reserved Noyra configuration setting.")
    current = get_settings().model_dump()
    current[setting_key] = value
    try:
        normalized = getattr(Settings.model_validate(current), setting_key)
    except Exception:
        raise ValueError("Invalid value for the requested Noyra setting.") from None
    cipher = _cipher()
    encrypted_value = _encrypt(cipher, setting_key, normalized)
    await pool().execute(
        """
        INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
        VALUES($1, $2, NOW())
        ON CONFLICT(setting_key) DO UPDATE
        SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()
        """,
        setting_key,
        encrypted_value,
    )
    # Keep the shared cached Settings object in sync for modules/services
    # already imported in this process; the next startup also reloads DB values.
    get_settings().__dict__.update(Settings.model_validate(current).__dict__)
