from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)


class OwletError(RuntimeError):
    pass


class OwletClient:
    """Minimal client for The Owlet's standard reseller API v2."""

    def __init__(self) -> None:
        settings = get_settings()
        self.api_key = str(settings.OWLET_API_KEY or "").strip()
        self.base_url = str(settings.OWLET_API_URL or "https://theowlet.com/api/v2").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def request(self, action: str, **params):
        if not self.configured:
            raise OwletError("Owlet API key is not configured. Add OWLET_API_KEY in Railway Variables.")
        payload = {"key": self.api_key, "action": action, **params}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(self.base_url, data=payload)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[OWLET] API request failed for action=%s: %s", action, exc)
            raise OwletError("Owlet API request failed. Check provider availability and try again.") from exc

        if isinstance(data, dict) and data.get("error"):
            raise OwletError(str(data["error"])[:500])
        return data

    async def services(self):
        data = await self.request("services")
        if not isinstance(data, list):
            raise OwletError("Unexpected services response from Owlet.")
        return data

    async def balance(self):
        data = await self.request("balance")
        if not isinstance(data, dict):
            raise OwletError("Unexpected balance response from Owlet.")
        return data

    async def add_order(self, service_id: int, link: str, quantity: int):
        return await self.request("add", service=int(service_id), link=link, quantity=int(quantity))

    async def order_status(self, order_id: str):
        return await self.request("status", order=str(order_id))


owlet_client = OwletClient()


def format_rate(value) -> str:
    try:
        return f"{Decimal(str(value)).normalize():f}"
    except (InvalidOperation, ValueError, TypeError):
        return str(value or "N/A")
