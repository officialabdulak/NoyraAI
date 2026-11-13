from __future__ import annotations

import logging

import httpx

from .base import AIProvider, ProviderResult, ProviderAPIError


logger = logging.getLogger(__name__)


class AnthropicProvider(AIProvider):
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
    ):
        self.api_key = (
            api_key
            or ""
        ).strip()

        self.base_url = (
            base_url
            or ""
        ).strip().rstrip("/")

        self.model = (
            model
            or ""
        ).strip()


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

        payload = {
            "model": self.model,
            "max_tokens": 220,
            "temperature": float(temperature),
            "system": system,
            "messages": [
                {
                    "role": "user",
                    "content": user,
                }
            ],
        }

        url = (
            f"{self.base_url}"
            "/v1/messages"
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
                        "x-api-key": self.api_key,
                        "anthropic-version":
                            "2023-06-01",
                        "content-type":
                            "application/json",
                        "accept":
                            "application/json",
                    },
                    json=payload,
                )

        except httpx.TimeoutException as exc:
            raise ProviderAPIError("anthropic", "request timed out", model=self.model) from exc

        except httpx.RequestError as exc:
            raise ProviderAPIError("anthropic", f"request failed: {exc}", model=self.model) from exc

        if (
            response.status_code < 200
            or response.status_code >= 300
        ):
            body = (
                response.text
                or ""
            ).strip()

            logger.warning("[AI PROVIDER] Anthropic returned HTTP %s", response.status_code)
            raise ProviderAPIError(
                "anthropic",
                "request rejected by provider",
                model=self.model,
                status_code=response.status_code,
                response_body=body[:4000].replace(self.api_key, "[REDACTED]"),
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
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        return ProviderResult(
            text=text,
            provider=self.name,
            model=self.model,
            input_tokens=int(input_tokens) if input_tokens is not None else None,
            output_tokens=int(output_tokens) if output_tokens is not None else None,
            total_tokens=(int(input_tokens) + int(output_tokens))
                if input_tokens is not None and output_tokens is not None else None,
        )


    @staticmethod
    def _extract_text(
        data: dict,
    ) -> str:
        if not isinstance(
            data,
            dict,
        ):
            return ""

        content = data.get(
            "content"
        )

        if not isinstance(
            content,
            list,
        ):
            return ""

        pieces: list[str] = []

        for item in content:
            if not isinstance(
                item,
                dict,
            ):
                continue

            if (
                item.get("type")
                != "text"
            ):
                continue

            value = item.get(
                "text"
            )

            if value:
                pieces.append(
                    str(value)
                )

        return "\n".join(
            pieces
        ).strip()
