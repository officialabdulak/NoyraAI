from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)


class OwletError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = bool(uncertain)


class OwletClient:
    """Minimal client for The Owlet's standard reseller API v2.

    Read credentials from shared Settings on every request so keys entered
    through Noyra's encrypted Neon configuration panel take effect immediately.
    """

    @property
    def api_key(self) -> str:
        return str(get_settings().OWLET_API_KEY or "").strip()

    @property
    def base_url(self) -> str:
        return str(get_settings().OWLET_API_URL or "https://theowlet.com/api/v2").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def request(self, action: str, **params):
        api_key = self.api_key
        if not api_key:
            raise OwletError(
                "Owlet API key is not configured. Set it in Admin Panel → "
                "System / Bot Status → SMM API Settings."
            )
        payload = {"key": api_key, "action": action, **params}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(self.base_url, data=payload)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[OWLET] API request failed for action=%s: %s", action, exc)
            raise OwletError("Owlet API request failed. Check provider availability and try again.", uncertain=True) from exc

        if isinstance(data, dict) and data.get("error"):
            if action == "cancel":
                logger.warning(
                    "[OWLET] Cancel API rejected request: order_ids=%s error=%s",
                    str(params.get("orders") or "")[:500], str(data["error"])[:500],
                )
            raise OwletError(str(data["error"])[:500])
        if action == "cancel":
            logger.info(
                "[OWLET] Cancel API response received: order_ids=%s response=%s",
                str(params.get("orders") or "")[:500], repr(data)[:700],
            )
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

    async def cancel_orders(self, order_ids: list[str]):
        """Request cancellation for one or more Owlet provider orders."""
        clean_ids = [str(value).strip() for value in order_ids if str(value).strip()]
        if not clean_ids or len(clean_ids) > 100:
            raise OwletError("Provide between 1 and 100 valid Owlet order IDs.")
        if any(not value.isdigit() for value in clean_ids):
            raise OwletError("Owlet order IDs must contain digits only.")
        return await self.request("cancel", orders=",".join(clean_ids))


owlet_client = OwletClient()


def format_rate(value) -> str:
    try:
        return f"{Decimal(str(value)).normalize():f}"
    except (InvalidOperation, ValueError, TypeError):
        return str(value or "N/A")
