from __future__ import annotations

import asyncio
import logging

from ..config import get_settings
from ..db import close, connect
from ..secure_config import load_encrypted_settings

logger = logging.getLogger(__name__)

CONFIG_KEYS = {
    "OAAKETH_BOT_TOKEN",
    "OAAKETH_BOT_ENABLED",
    "OAAKETH_VIP_BOT_TOKEN",
    "OAAKETH_GROUPS_JSON",
    "SUPER_ADMIN_IDS",
}


async def _load_config() -> tuple[str, bool]:
    await load_encrypted_settings(include_keys=CONFIG_KEYS, require_bot_token=False)
    settings = get_settings()
    return str(settings.OAAKETH_BOT_TOKEN or "").strip(), bool(settings.OAAKETH_BOT_ENABLED)


async def _run() -> None:
    settings = get_settings()
    await connect(settings.DATABASE_URL, initialize_schema=False)
    from .runtime import oaaketh_runtime
    last_signature = None
    try:
        while True:
            token, enabled = await _load_config()
            signature = (token, enabled)
            if signature != last_signature:
                try:
                    await oaaketh_runtime.reload()
                    last_signature = signature
                    logger.info("[OAAKETH SERVICE] Configuration refreshed; enabled=%s token_configured=%s", enabled, bool(token and token != "0"))
                except Exception:
                    logger.exception("[OAAKETH SERVICE] Bot start/reload failed; will retry without affecting other services")
            await asyncio.sleep(20)
    finally:
        await oaaketh_runtime.stop()
        await close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


if __name__ == "__main__":
    run()
