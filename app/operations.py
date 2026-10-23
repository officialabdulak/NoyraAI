"""Persistent fail-closed operational controls for Korvex Reply Bot."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from aiogram import Bot
from .db import pool
from .config import get_settings

logger = logging.getLogger(__name__)
PUBLIC_PAUSED = "Reply generation is temporarily paused due to technical issues. Please try again later."
PUBLIC_MAINTENANCE = "Korvex Reply Bot is temporarily under maintenance. Please try again later."
PUBLIC_STOPPED = "Korvex Reply Bot is temporarily unavailable. Please try again later."

async def setting(key: str, default: str = "") -> str:
    value = await pool().fetchval("SELECT value FROM bot_settings WHERE key=$1", key)
    return str(value) if value is not None else default

async def set_setting(key: str, value: str) -> None:
    await pool().execute("""INSERT INTO bot_settings(key,value) VALUES($1,$2)
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()""", key, value)

async def mode() -> str:
    return await setting("system_mode", "active")

async def generation_guard() -> None:
    current = await mode()
    if current == "maintenance":
        raise PermissionError(PUBLIC_MAINTENANCE)
    if current == "stopped":
        raise PermissionError(PUBLIC_STOPPED)
    if await setting("ai_generation_paused", "false") == "true" or await setting("ai_manual_paused", "false") == "true":
        raise PermissionError(PUBLIC_PAUSED)

async def on_provider_failure(exc: Exception, provider: str) -> bool:
    """Detect quota/billing/auth outages, pause generation and alert admins once.

    True indicates a terminal provider failure, including HTTP 402/403 and
    applicable HTTP 429 billing/quota errors. 429 is treated conservatively;
    a rate-limit failure does not automatically mark funds as exhausted.
    """
    message = str(exc).lower()
    terminal = any(token in message for token in (
        "http 401", "http 402", "http 403",
        "insufficient", "exhausted", "billing", "quota", "credit",
        "invalid api key", "authentication", "not configured",
    ))
    if not terminal:
        return False
    # Persistence is important across parallel workers and Railway restarts.
    result = await pool().fetchval("""INSERT INTO bot_settings(key,value)
        VALUES('ai_generation_paused','true')
        ON CONFLICT(key) DO UPDATE SET value='true',updated_at=NOW()
        WHERE bot_settings.value <> 'true' RETURNING value""")
    logger.error("Generation paused due to provider failure: %s (%s)", provider, type(exc).__name__)
    if result:
        await alert_admins(provider, str(exc))
    return True

async def alert_admins(provider: str, reason: str) -> None:
    admins = get_settings().super_admin_ids
    if not admins:
        logger.error("AI provider outage but no SUPER_ADMIN_IDS configured")
        return
    # Sanitized provider error; never forward raw provider HTTP response bodies.
    safe_reason = (f"{type(reason).__name__}: provider unavailable" if len(reason) > 140 else reason[:140].replace('<','').replace('>',''))
    bot = Bot(token=get_settings().BOT_TOKEN)
    try:
        for admin_id in admins:
            try:
                await bot.send_message(admin_id,
                    "🚨 KORVEX REPLY BOT — AI PAUSED\n"
                    f"Provider: {provider}\nReason: {safe_reason}\n"
                    "Generation has been disabled. Check your provider and use /ai_resume after fixing it.")
            except Exception:
                logger.exception("Unable to notify super admin %s", admin_id)
    finally:
        await bot.session.close()
