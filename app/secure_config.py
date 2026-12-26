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

_EXCLUDED_KEYS = {"DATABASE_URL", "WALLET_ENCRYPTION_KEY_PREVIOUS"}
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
        migration_row = await conn.fetchrow(
            "SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1",
            "NEON_CONFIG_MIGRATION_ENABLED",
        )
        if migration_row:
            migration_enabled = bool(_decrypt(
                cipher,
                "NEON_CONFIG_MIGRATION_ENABLED",
                str(migration_row["encrypted_value"]),
            ))
        else:
            migration_enabled = bool(current_values.get("NEON_CONFIG_MIGRATION_ENABLED", True))
            await conn.execute(
                """
                INSERT INTO noyra_runtime_config(setting_key, encrypted_value)
                VALUES($1, $2)
                ON CONFLICT(setting_key) DO NOTHING
                """,
                "NEON_CONFIG_MIGRATION_ENABLED",
                _encrypt(cipher, "NEON_CONFIG_MIGRATION_ENABLED", migration_enabled),
            )
        if migration_enabled:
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
        if setting_key not in selected_keys:
            continue

        # Neon is the source of truth. Railway values are used only to seed
        # missing rows above or as a recovery fallback for a missing token.
        if setting_key == "BOT_TOKEN":
            try:
                database_token = str(
                    _decrypt(cipher, setting_key, str(row["encrypted_value"])) or ""
                ).strip()
            except Exception:
                database_token = ""
            if migration_enabled and has_environment_bot_token:
                # During the import phase, validate the current Railway token
                # and refresh Neon with it after successful Telegram validation.
                merged["BOT_TOKEN"] = environment_bot_token
            elif database_token and database_token != "0":
                merged["BOT_TOKEN"] = database_token
            elif has_environment_bot_token:
                merged["BOT_TOKEN"] = environment_bot_token
            continue
        if selective and setting_key in {"OAAKETH_BOT_TOKEN", "OAAKETH_VIP_BOT_TOKEN"}:
            environment_value = os.environ.get(setting_key, "").strip()
            if environment_value and environment_value != "0":
                merged[setting_key] = environment_value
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


_SERVICE_SETTING_KEYS = {
    "NOYRA_WORKER_GROUP",
    "NOYRA_WORKERS_ENABLED",
    "GAS_WORKER_ENABLED",
    "GAS_RECONCILIATION_WORKER_ENABLED",
    "PAYSTACK_CUSTOMER_EMAIL",
}

_SERVICE_NAMES = {
    "noyraai", "noyraai2", "noyraai3", "noyraai4", "noyraai5",
}
_WORKER_CONTROL_KEYS = {
    "NOYRA_WORKER_GROUP",
    "NOYRA_WORKERS_ENABLED",
    "GAS_WORKER_ENABLED",
    "GAS_RECONCILIATION_WORKER_ENABLED",
}


async def get_service_runtime_setting(service_name: str, setting_key: str, default: Any = None) -> Any:
    """Read one replica-scoped setting from encrypted Neon configuration."""
    service = str(service_name or "").strip().lower()
    key = str(setting_key or "").strip().upper()
    if service not in _SERVICE_NAMES or key not in _WORKER_CONTROL_KEYS:
        raise ValueError("Unknown service worker setting.")
    scoped_key = f"SERVICE:{service}:{key}"
    row = await pool().fetchrow(
        "SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1",
        scoped_key,
    )
    if not row:
        return default
    try:
        return _decrypt(_cipher(), scoped_key, str(row["encrypted_value"]))
    except Exception:
        raise RuntimeError(f"Could not authenticate service configuration setting: {key}") from None


async def set_service_runtime_setting(service_name: str, setting_key: str, value: Any) -> None:
    """Encrypt and update one allow-listed replica worker control in Neon."""
    service = str(service_name or "").strip().lower()
    key = str(setting_key or "").strip().upper()
    if service not in _SERVICE_NAMES or key not in _WORKER_CONTROL_KEYS:
        raise ValueError("Unknown service worker setting.")
    if key in {"NOYRA_WORKERS_ENABLED", "GAS_WORKER_ENABLED", "GAS_RECONCILIATION_WORKER_ENABLED"}:
        normalized: Any = bool(value)
    elif key == "NOYRA_WORKER_GROUP":
        normalized = str(value or "").strip().lower()
        from .workers import SUPPORTED_GROUPS
        if normalized not in SUPPORTED_GROUPS:
            raise ValueError("Unsupported worker group.")
    else:
        raise ValueError("Unsupported worker setting.")
    scoped_key = f"SERVICE:{service}:{key}"
    encrypted_value = _encrypt(_cipher(), scoped_key, normalized)
    await pool().execute(
        """
        INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
        VALUES($1, $2, NOW())
        ON CONFLICT(setting_key) DO UPDATE
        SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()
        """,
        scoped_key,
        encrypted_value,
    )


async def load_service_runtime_settings() -> dict[str, Any]:
    """Import and load replica-specific Railway settings from encrypted Neon rows."""
    service_id = os.environ.get("RAILWAY_SERVICE_ID", "").strip()
    service_names = {
        "af860cbe-2b02-45d2-8338-f920f90c4ee3": "noyraai",
        "e51b78bf-d4d8-4109-94fc-9f1776b349e5": "noyraai2",
        "144c2383-8ae8-4acc-9821-e3e729c18f44": "noyraai3",
        "02872a47-cadc-4639-9f2b-49c7e540f85d": "noyraai4",
        "33790082-0552-405e-8420-003e4e36b935": "noyraai5",
    }
    raw_service_name = os.environ.get("RAILWAY_SERVICE_NAME", "").strip().lower()
    service_name = service_names.get(service_id) or "".join(
        character for character in raw_service_name if character.isalnum()
    )
    if not service_name:
        # Local development keeps using the process environment.
        return {}

    cipher = _cipher()
    migration_enabled = await get_encrypted_setting("NEON_CONFIG_MIGRATION_ENABLED", True)
    imported: dict[str, Any] = {}
    for setting_key in sorted(_SERVICE_SETTING_KEYS):
        environment_value = os.environ.get(setting_key)
        normalized = str(environment_value).strip() if environment_value is not None else ""
        scoped_key = f"SERVICE:{service_name}:{setting_key}"
        if migration_enabled and normalized:
            encrypted_value = _encrypt(cipher, scoped_key, normalized)
            await pool().execute(
                """
                INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
                VALUES($1, $2, NOW())
                ON CONFLICT(setting_key) DO NOTHING
                """,
                scoped_key,
                encrypted_value,
            )
        row = await pool().fetchrow(
            "SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1",
            scoped_key,
        )
        if not row:
            if normalized:
                imported[setting_key] = normalized
            continue
        try:
            imported[setting_key] = _decrypt(
                cipher, scoped_key, str(row["encrypted_value"])
            )
        except Exception:
            raise RuntimeError(
                f"Could not authenticate service configuration setting: {setting_key}"
            ) from None

    logger.info(
        "Encrypted service configuration loaded for %s (%s settings); values were not logged.",
        service_name,
        len(imported),
    )
    return imported


# X Boost rates are dynamic commercial values encrypted in the shared Neon
# runtime configuration table and read by every replica at order time.
_X_BOOST_RATE_DEFAULTS = {
    "likes_regular": "2.5", "likes_special": "3",
    "reposts_regular": "12", "reposts_special": "15",
    "bookmarks_regular": "4", "bookmarks_special": "5",
    "views_quick_regular": "15", "views_quick_special": "20",
    "views_slow_regular": "10", "views_slow_special": "15",
    "comments_random": "20", "comments_custom": "25",
}
_X_BOOST_RATE_KEYS = frozenset(_X_BOOST_RATE_DEFAULTS)


def _x_boost_rate_key(key: str) -> str:
    normalized = str(key or "").strip().lower()
    if normalized not in _X_BOOST_RATE_KEYS:
        raise ValueError("Unknown X Boost rate.")
    return f"X_BOOST_RATE:{normalized}"


def _normalize_x_boost_rate(key: str, value: Any) -> str:
    from decimal import Decimal, InvalidOperation
    try:
        rate = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Enter a valid numeric credit rate.") from None
    if not rate.is_finite() or rate <= 0 or rate > Decimal("100000"):
        raise ValueError("Rate must be greater than zero and no more than 100,000 credits.")
    fractional_allowed = key in {"likes_regular", "likes_special"}
    if not fractional_allowed and rate != rate.to_integral_value():
        raise ValueError("This service rate must be a whole number of credits.")
    if fractional_allowed and max(0, -rate.as_tuple().exponent) > 2:
        raise ValueError("Like rates support up to 2 decimal places.")
    return format(rate.normalize(), "f")


async def get_x_boost_rates() -> dict[str, str]:
    """Seed missing encrypted defaults once, then return Neon as source of truth."""
    cipher = _cipher()
    encrypted_rows: dict[str, str] = {}
    async with pool().acquire() as conn:
        async with conn.transaction():
            for key, default in _X_BOOST_RATE_DEFAULTS.items():
                scoped_key = _x_boost_rate_key(key)
                await conn.execute(
                    """INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
                       VALUES($1, $2, NOW()) ON CONFLICT(setting_key) DO NOTHING""",
                    scoped_key, _encrypt(cipher, scoped_key, default),
                )
            rows = await conn.fetch(
                "SELECT setting_key, encrypted_value FROM noyra_runtime_config WHERE setting_key LIKE 'X_BOOST_RATE:%'"
            )
            for row in rows:
                encrypted_rows[str(row["setting_key"])] = str(row["encrypted_value"])
    result: dict[str, str] = {}
    for key, default in _X_BOOST_RATE_DEFAULTS.items():
        scoped_key = _x_boost_rate_key(key)
        encrypted = encrypted_rows.get(scoped_key)
        if not encrypted:
            result[key] = default
            continue
        try:
            result[key] = _normalize_x_boost_rate(key, _decrypt(cipher, scoped_key, encrypted))
        except Exception as exc:
            raise RuntimeError(f"Could not authenticate X Boost rate: {key}") from exc
    return result


async def get_x_boost_rate(key: str) -> str:
    normalized = str(key or "").strip().lower()
    scoped_key = _x_boost_rate_key(normalized)
    cipher = _cipher()
    default = _X_BOOST_RATE_DEFAULTS[normalized]
    await pool().execute(
        """INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
           VALUES($1, $2, NOW()) ON CONFLICT(setting_key) DO NOTHING""",
        scoped_key, _encrypt(cipher, scoped_key, default),
    )
    row = await pool().fetchrow(
        "SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1",
        scoped_key,
    )
    if not row:
        return default
    try:
        return _normalize_x_boost_rate(normalized, _decrypt(cipher, scoped_key, str(row["encrypted_value"])))
    except Exception as exc:
        raise RuntimeError(f"Could not authenticate X Boost rate: {normalized}") from exc


async def set_x_boost_rate(key: str, value: Any) -> str:
    normalized = str(key or "").strip().lower()
    scoped_key = _x_boost_rate_key(normalized)
    rate = _normalize_x_boost_rate(normalized, value)
    encrypted_value = _encrypt(_cipher(), scoped_key, rate)
    await pool().execute(
        """INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
           VALUES($1, $2, NOW())
           ON CONFLICT(setting_key) DO UPDATE
           SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()""",
        scoped_key, encrypted_value,
    )
    return rate
