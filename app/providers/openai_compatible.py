from __future__ import annotations

import logging
from typing import Any

import httpx

from .base import AIProvider, ProviderResult, ProviderAPIError


logger = logging.getLogger(__name__)


class OpenAICompatibleProvider(AIProvider):
    """
    Generic adapter for OpenAI-compatible chat-completions APIs.

    Used by Noyra for providers such as:
    - DeepSeek
    - OpenAI-compatible endpoints
    - xAI / Grok

    Provider-specific request fields can be supplied through extra_body.
    """

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        base_url: str,
        model: str,
        extra_body: dict | None = None,
    ):
        self.name = (name or "").strip()
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or "").strip().rstrip("/")
        self.model = (model or "").strip()
        self.extra_body = dict(extra_body or {})


    async def complete(
        self,
        system: str,
        user: str,
        temperature: float = 0.8,
    ) -> ProviderResult:
        if not self.api_key:
            raise ProviderAPIError(self.name, "API key is not configured", model=self.model)

        if not self.base_url:
            raise ProviderAPIError(self.name, "base URL is not configured", model=self.model)

        if not self.model:
            raise ProviderAPIError(self.name, "model is not configured", model=self.model)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": system,
                },
                {
                    "role": "user",
                    "content": user,
                },
            ],
            "temperature": float(temperature),
        }

        # Provider-specific options are intentionally applied last.
        # This keeps DeepSeek/xAI-specific extensions isolated from
        # the rest of the generation pipeline.
        payload.update(
            self.extra_body
        )

        url = (
            f"{self.base_url}"
            "/chat/completions"
        )

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(
                    45.0,
                    connect=15.0,
                )
            ) as client:
                response = await client.post(
                    url,
                    headers={
                        "Authorization":
                            f"Bearer {self.api_key}",
                        "Content-Type":
                            "application/json",
                        "Accept":
                            "application/json",
                    },
                    json=payload,
                )

        except httpx.TimeoutException as exc:
            raise ProviderAPIError(self.name, "request timed out", model=self.model) from exc

        except httpx.RequestError as exc:
            raise ProviderAPIError(self.name, f"request failed: {exc}", model=self.model) from exc

        if response.status_code < 200 or response.status_code >= 300:
            body = (
                response.text
                or ""
            ).strip()

            # Keep logs useful without ever exposing API keys.
            safe_body = body[:4000]
            logger.warning("[AI PROVIDER] %s returned HTTP %s", self.name, response.status_code)
            raise ProviderAPIError(
                self.name,
                "request rejected by provider",
                model=self.model,
                status_code=response.status_code,
                response_body=safe_body.replace(self.api_key, "[REDACTED]"),
            )

        try:
            data = response.json()

        except ValueError as exc:
            raise ProviderAPIError(self.name, "provider returned invalid JSON", model=self.model) from exc

        text = self._extract_text(
            data
        )

        if not text:
            raise ProviderAPIError(self.name, "provider returned an empty completion", model=self.model)

        usage = data.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        return ProviderResult(
            text=text,
            provider=self.name,
            model=self.model,
            input_tokens=int(prompt_tokens) if prompt_tokens is not None else None,
            output_tokens=int(completion_tokens) if completion_tokens is not None else None,
            total_tokens=int(usage.get("total_tokens")) if usage.get("total_tokens") is not None else None,
        cache_hit_input_tokens=(int(usage.get("prompt_cache_hit_tokens", 0)) if usage.get("prompt_cache_hit_tokens") is not None else None),
        cache_miss_input_tokens=(int(usage.get("prompt_cache_miss_tokens", 0)) if usage.get("prompt_cache_miss_tokens") is not None else None),
        )


    @staticmethod
    def _extract_text(
        data: dict,
    ) -> str:
        """
        Extract the visible assistant response from a standard
        OpenAI-compatible chat-completions response.

        Reasoning/thinking fields are intentionally ignored because
        Noyra only needs the final user-facing reply text.
        """
        if not isinstance(
            data,
            dict,
        ):
            return ""

        choices = data.get(
            "choices"
        )

        if not isinstance(
            choices,
            list,
        ) or not choices:
            return ""

        first = choices[0]

        if not isinstance(
            first,
            dict,
        ):
            return ""

        message = first.get(
            "message"
        )

        if isinstance(
            message,
            dict,
        ):
            content = message.get(
                "content"
            )

            if isinstance(
                content,
                str,
            ):
                return content.strip()

            # Some compatible providers may return structured content.
            if isinstance(
                content,
                list,
            ):
                pieces: list[str] = []

                for item in content:
                    if isinstance(
                        item,
                        str,
                    ):
                        pieces.append(
                            item
                        )

                    elif isinstance(
                        item,
                        dict,
                    ):
                        value = (
                            item.get("text")
                            or item.get("content")
                            or ""
                        )

                        if value:
                            pieces.append(
                                str(value)
                            )

                return "\n".join(
                    pieces
                ).strip()

        # Defensive compatibility fallback for uncommon envelopes.
        text = first.get(
            "text"
        )

        if isinstance(
            text,
            str,
        ):
            return text.strip()

        return ""
