from __future__ import annotations

import logging

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)


class TheOwletError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = bool(uncertain)


class TheOwletClient:
    """Separate client for the-owlet.com reseller API v2."""

    @property
    def api_key(self) -> str:
        return str(get_settings().THE_OWLET_API_KEY or "").strip()

    @property
    def base_url(self) -> str:
        return str(get_settings().THE_OWLET_API_URL or "https://the-owlet.com/api/v2").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def request(self, action: str, **params):
        if not self.api_key:
            raise TheOwletError("The Owlet API key is not configured. Set it in Super Admin → SMM API Settings.")
        payload = {"key": self.api_key, "action": action, **params}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(self.base_url, data=payload)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[THE_OWLET] API request failed for action=%s: %s", action, exc)
            raise TheOwletError("The Owlet API request failed. Check provider availability and try again.", uncertain=(action == "add")) from exc
        if isinstance(data, dict) and data.get("error"):
            raise TheOwletError(str(data["error"])[:500])
        return data

    async def services(self):
        data = await self.request("services")
        if not isinstance(data, list):
            raise TheOwletError("Unexpected services response from The Owlet.")
        return data

    async def balance(self):
        data = await self.request("balance")
        if not isinstance(data, dict):
            raise TheOwletError("Unexpected balance response from The Owlet.")
        return data

    async def add_order(self, service_id: int, link: str, quantity: int):
        return await self.request("add", service=int(service_id), link=link, quantity=int(quantity))

    async def order_status(self, order_id: str):
        return await self.request("status", order=str(order_id))

    async def add_order(self, service_id: int, link: str, quantity: int):
        return await self.request("add", service=int(service_id), link=link, quantity=int(quantity))

    async def order_status(self, order_id: str):
        return await self.request("status", order=str(order_id))


the_owlet_client = TheOwletClient()
