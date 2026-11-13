from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass


def sanitize_error_body(value: str, secrets: tuple[str, ...] = ()) -> str:
    clean = str(value or "")
    for secret in secrets:
        if secret:
            clean = clean.replace(secret, "[REDACTED]")
    clean = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[REDACTED]", clean)
    clean = re.sub(
        r"""(?i)(["']?(?:api[_-]?key|authorization|token)["']?\s*[:=]\s*["']?)[^"'&,\s}]+""",
        r"\1[REDACTED]",
        clean,
    )
    return clean[:4000]


class ProviderAPIError(RuntimeError):
    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        response_body: str = "",
    ):
        self.provider = provider
        self.status_code = status_code
        self.response_body = sanitize_error_body(response_body)
        detail = f"{provider} provider error"
        if status_code is not None:
            detail += f" (HTTP {status_code})"
        if message:
            detail += f": {message}"
        super().__init__(detail)


@dataclass
class ProviderResult:
    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


class AIProvider(ABC):
    """Common interface for all Noyra AI providers."""

    name: str
    model: str

    @abstractmethod
    async def complete(
        self,
        system: str,
        user: str,
        temperature: float = 0.8,
    ) -> ProviderResult:
        """Generate a completion and return final text and provider metadata."""
        raise NotImplementedError
