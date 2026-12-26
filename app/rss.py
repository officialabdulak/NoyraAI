from __future__ import annotations

import logging

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)


class RssError(RuntimeError):
    """Provider error; uncertain=True means the order may have been accepted."""

    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = bool(uncertain)


class RssClient:
    """Really Simple Social standard reseller API v2 client.

    Credentials are read from shared Settings on every request so API keys
    saved through Noyra's encrypted Neon configuration screen take effect
    immediately without a Railway redeploy.
    """

    @property
    def api_key(self) -> str:
        return str(get_settings().RSS_API_KEY or "").strip()

    @property
    def base_url(self) -> str:
        return str(
            get_settings().RSS_API_URL or "https://reallysimplesocial.com/api/v2"
        ).strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def request(self, action: str, **params):
        api_key = self.api_key
        if not api_key:
            raise RssError(
                "Really Simple Social API key is not configured. Set it in "
                "Admin Panel → System / Bot Status → SMM API Settings."
            )
        payload = {"key": api_key, "action": action, **params}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(self.base_url, data=payload)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[RSS] API request failed for action=%s: %s", action, exc)
            raise RssError(
                "Really Simple Social API request failed. Check provider availability "
                "and the configured API endpoint.", uncertain=True
            ) from exc

        if isinstance(data, dict) and data.get("error"):
            raise RssError(str(data["error"])[:500])
        return data

    async def services(self):
        data = await self.request("services")
        if not isinstance(data, list):
            raise RssError("Unexpected services response from Really Simple Social.")
        return data

    async def balance(self):
        data = await self.request("balance")
        if not isinstance(data, dict):
            raise RssError("Unexpected balance response from Really Simple Social.")
        return data

    async def add_order(self, service_id: int, link: str, quantity: int):
        return await self.request(
            "add", service=int(service_id), link=link, quantity=int(quantity)
        )

    async def add_comment_order(self, service_id: int, link: str, quantity: int,
                                comments: list[str] | None = None):
        params = {"service": int(service_id), "link": link, "quantity": int(quantity)}
        if comments is not None:
            clean = [str(line).strip() for line in comments if str(line).strip()]
            if len(clean) != int(quantity):
                raise ValueError("Custom comment count must match quantity.")
            params["comments"] = "\\n".join(clean)
        return await self.request("add", **params)

    async def order_status(self, order_id: str):
        return await self.request("status", order=str(order_id))


rss_client = RssClient()
