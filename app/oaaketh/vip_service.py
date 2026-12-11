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


async def _run() -> None:
    settings = get_settings()
    await connect(settings.DATABASE_URL, initialize_schema=False)
    from .vip_runtime import oaaketh_vip_runtime
    last_token = None
    try:
        while True:
            await load_encrypted_settings(include_keys=CONFIG_KEYS, require_bot_token=False)
            token = str(get_settings().OAAKETH_VIP_BOT_TOKEN or "").strip()
            if token != last_token:
                try:
                    await oaaketh_vip_runtime.reload()
                    last_token = token
                    logger.info("[OAAKETH VIP SERVICE] Configuration refreshed; token_configured=%s", bool(token and token != "0"))
                except Exception:
                    logger.exception("[OAAKETH VIP SERVICE] Bot start/reload failed; will retry without affecting other services")
            await asyncio.sleep(20)
    finally:
        await oaaketh_vip_runtime.stop()
        await close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


if __name__ == "__main__":
    run()
