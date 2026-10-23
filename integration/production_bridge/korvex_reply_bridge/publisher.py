from __future__ import annotations

import logging

import httpx

from .config import (
    KORVEX_REPLY_BRIDGE_URL,
    KORVEX_REPLY_BRIDGE_SECRET,
    KORVEX_REPLY_BRIDGE_TIMEOUT,
    bridge_is_configured,
)

logger = logging.getLogger(__name__)


class ReplyBridgePublisher:
    """Small, non-critical HTTP bridge from Korvex Production to Korvex Reply."""

    def __init__(
        self,
        base_url: str | None = None,
        secret: str | None = None,
        timeout: float | None = None,
    ):
        self.base_url = (
            base_url.strip().rstrip("/")
            if base_url
            else KORVEX_REPLY_BRIDGE_URL
        )
        self.secret = secret.strip() if secret else KORVEX_REPLY_BRIDGE_SECRET
        self.timeout = (
            float(timeout)
            if timeout is not None
            else KORVEX_REPLY_BRIDGE_TIMEOUT
        )

    def is_configured(self) -> bool:
        if self.base_url and self.secret:
            return True
        return bridge_is_configured()

    async def _post(self, path: str, payload: dict) -> bool:
        if not self.is_configured():
            logger.debug("[KORVEX REPLY BRIDGE] Bridge is not configured; skipping %s", path)
            return False

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url}{path}",
                    headers={
                        "X-Korvex-Bridge-Secret": self.secret,
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )

            if 200 <= response.status_code < 300:
                return True

            logger.warning(
                "[KORVEX REPLY BRIDGE] Request failed %s %s: %s",
                response.status_code,
                path,
                response.text[:500],
            )
            return False

        except httpx.TimeoutException:
            logger.warning("[KORVEX REPLY BRIDGE] Request timed out: %s", path)
            return False
        except Exception as exc:
            logger.warning("[KORVEX REPLY BRIDGE] Request failed: %s | %s", path, exc)
            return False

    async def publish_stream_tweet(
        self,
        *,
        tweet_id: str,
        tweet_url: str,
        tweet_text: str,
        client_id: str,
        client_x_user_id: str | None,
        client_username: str,
        quest_code: str | None = None,
        created_at: str | None = None,
    ) -> bool:
        return await self._post(
            "/internal/stream-tweet",
            {
                "tweet_id": str(tweet_id),
                "tweet_url": str(tweet_url),
                "tweet_text": str(tweet_text or ""),
                "client_id": str(client_id),
                "client_x_user_id": (
                    str(client_x_user_id)
                    if client_x_user_id is not None
                    else None
                ),
                "client_username": str(client_username),
                "quest_code": str(quest_code) if quest_code else None,
                "created_at": str(created_at) if created_at else None,
            },
        )

    async def sync_client(
        self,
        *,
        client_id: str,
        x_user_id: str | None,
        username: str,
        active: bool = True,
        reply_bot_enabled: bool = True,
        policy: dict | None = None,
    ) -> bool:
        return await self._post(
            "/internal/sync-client",
            {
                "client_id": str(client_id),
                "x_user_id": str(x_user_id) if x_user_id is not None else None,
                "username": str(username),
                "active": bool(active),
                "reply_bot_enabled": bool(reply_bot_enabled),
                "policy": policy or {},
            },
        )

    async def sync_user(
        self,
        *,
        telegram_id: int,
        role: str,
        active: bool = True,
        creator_id: str | None = None,
    ) -> bool:
        clean_role = str(role).strip().lower()
        if clean_role not in {"creator", "admin", "super_admin"}:
            logger.warning("[KORVEX REPLY BRIDGE] Invalid role supplied: %s", role)
            return False

        return await self._post(
            "/internal/sync-user",
            {
                "telegram_id": int(telegram_id),
                "creator_id": str(creator_id) if creator_id is not None else None,
                "role": clean_role,
                "active": bool(active),
            },
        )
