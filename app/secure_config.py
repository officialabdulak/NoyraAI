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


async def load_encrypted_settings(
    include_keys: set[str] | None = None,
    require_bot_token: bool = True,
) -> bool:
    """
    Load encrypted settings from the shared database.

    The primary Noyra service loads its complete configuration and requires
    its Telegram token. Isolated bot services pass an explicit allow-list so
    they decrypt only the settings they need and do not load Noyra provider,
    payment, or personal-account secrets into their process.
    """
    settings = get_settings()
    master_key = os.environ.get("NOYRA_MASTER_KEY", "").strip()
    if not master_key or master_key == "0":
        raise RuntimeError(
            "NOYRA_MASTER_KEY is missing or still set to placeholder 0. "
            "Set the existing Master Key in the environment before startup."
        )

    selective = include_keys is not None
    selected_keys = (
        set(include_keys)
        if selective
        else {key for key in Settings.model_fields if key not in _EXCLUDED_KEYS}
    )
    if any(key not in Settings.model_fields or key in _EXCLUDED_KEYS for key in selected_keys):
        raise ValueError("Encrypted settings allow-list contains an unknown or reserved key.")
    if require_bot_token and selective and "BOT_TOKEN" not in selected_keys:
        raise ValueError("BOT_TOKEN must be included when require_bot_token is enabled.")

    environment_bot_token = settings.BOT_TOKEN.strip()
    has_environment_bot_token = bool(environment_bot_token) and environment_bot_token != "0"
    cipher = _cipher()
    db = pool()
    async with db.acquire() as conn:
        await conn.execute(_TABLE_SQL)
        current_values = settings.model_dump(mode="json")
        for setting_key in selected_keys:
            encrypted_value = _encrypt(cipher, setting_key, current_values.get(setting_key))
            await conn.execute(
                """
                INSERT INTO noyra_runtime_config(setting_key, encrypted_value)
                VALUES($1, $2)
                ON CONFLICT(setting_key) DO NOTHING
                """,
                setting_key,
                encrypted_value,
            )

        if selective:
            rows = await conn.fetch(
                "SELECT setting_key, encrypted_value FROM noyra_runtime_config WHERE setting_key = ANY($1::text[])",
                sorted(selected_keys),
            )
        else:
            rows = await conn.fetch(
                "SELECT setting_key, encrypted_value FROM noyra_runtime_config"
            )
        # Permanently remove the retired TwitterAPI.io credential during migration.
        await conn.execute(
            "DELETE FROM noyra_runtime_config WHERE setting_key = $1",
            "TWITTERAPI_IO_API_KEY",
        )

    merged = settings.model_dump()
    for row in rows:
        setting_key = str(row["setting_key"])
        if setting_key == "BOT_TOKEN":
            if require_bot_token and not has_environment_bot_token:
                try:
                    merged["BOT_TOKEN"] = _decrypt(
                        cipher, setting_key, str(row["encrypted_value"])
                    )
                except Exception as exc:
                    raise RuntimeError(
                        "Could not authenticate the legacy encrypted Telegram bot token."
                    ) from exc
            continue
        if setting_key not in selected_keys:
            continue

        # Explicit non-placeholder Railway bot tokens can override the
        # encrypted recovery copy in isolated services. A value of 0 means
        # use the shared encrypted database value instead.
        environment_value = os.environ.get(setting_key, "").strip()
        # Allow the public-facing Paystack customer email to be managed as a
        # Railway variable without exposing or changing encrypted payment keys.
        if setting_key == "PAYSTACK_CUSTOMER_EMAIL" and environment_value and environment_value != "0":
            merged[setting_key] = environment_value
            continue
        if selective and setting_key in {"OAAKETH_BOT_TOKEN", "OAAKETH_VIP_BOT_TOKEN"}:
            if environment_value and environment_value != "0":
                merged[setting_key] = environment_value
                continue

        # Keep the global Gas UI release switch operable from Railway.
        # The remaining Gas purchase/network controls stay encrypted in Neon
        # and are managed separately by Super Admin.
        if setting_key in {"GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"} and environment_value in {"true", "false"}:
            merged[setting_key] = environment_value == "true"
            continue

        try:
            merged[setting_key] = _decrypt(
                cipher,
                setting_key,
                str(row["encrypted_value"]),
            )
        except Exception as exc:
            raise RuntimeError(
                f"Could not authenticate encrypted configuration setting: {setting_key}"
            ) from exc

    if require_bot_token and (
        not str(merged.get("BOT_TOKEN", "")).strip()
        or str(merged.get("BOT_TOKEN", "")).strip() == "0"
    ):
        raise RuntimeError(
            "BOT_TOKEN is missing. Set BOT_TOKEN in Railway or restore the legacy encrypted token."
        )

    try:
        validated = Settings.model_validate(merged)
    except Exception:
        raise RuntimeError(
            "Encrypted Noyra configuration failed validation; setting values were not logged."
        ) from None
    settings.__dict__.update(validated.__dict__)
    logger.info(
        "Encrypted configuration loaded (%s settings); secret values were not logged.",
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


async def get_encrypted_setting(setting_key: str, default: Any = None) -> Any:
    """Read and authenticate one encrypted runtime setting from Neon."""
    if setting_key not in Settings.model_fields or setting_key in _EXCLUDED_KEYS:
        raise ValueError("Unknown or reserved Noyra configuration setting.")
    row = await pool().fetchrow(
        "SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1",
        setting_key,
    )
    if not row:
        return default
    try:
        return _decrypt(_cipher(), setting_key, str(row["encrypted_value"]))
    except Exception as exc:
        raise RuntimeError(
            f"Could not authenticate encrypted configuration setting: {setting_key}"
        ) from exc


async def set_encrypted_settings(values: dict[str, Any]) -> None:
    """Validate and atomically persist multiple registered settings using AES-GCM."""
    if not values:
        return
    if any(
        setting_key not in Settings.model_fields or setting_key in _EXCLUDED_KEYS
        for setting_key in values
    ):
        raise ValueError("Unknown or reserved Noyra configuration setting.")
    current = get_settings().model_dump()
    current.update(values)
    try:
        validated = Settings.model_validate(current)
    except Exception:
        raise ValueError("Invalid value for the requested Noyra settings.") from None
    cipher = _cipher()
    encrypted_values = [
        (setting_key, _encrypt(cipher, setting_key, getattr(validated, setting_key)))
        for setting_key in values
    ]
    async with pool().acquire() as conn:
        async with conn.transaction():
            for setting_key, encrypted_value in encrypted_values:
                await conn.execute(
                    """
                    INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
                    VALUES($1, $2, NOW())
                    ON CONFLICT(setting_key) DO UPDATE
                    SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()
                    """,
                    setting_key,
                    encrypted_value,
                )
    # Keep the shared cached Settings object in sync without a restart.
    get_settings().__dict__.update(validated.__dict__)


async def set_encrypted_setting(setting_key: str, value: Any) -> None:
    """Persist one registered application setting using authenticated encryption."""
    await set_encrypted_settings({setting_key: value})
