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
    clean = re.sub(r"(?i)([?&]key=)[^&\s]+", r"\1[REDACTED]", clean)
    clean = re.sub(
        r"""(?i)(["']?(?:api[_-]?key|authorization|(?:access[_-]?)?token|secret|key)["']?\s*[:=]\s*["']?)[^"'&,\s}]+""",
        r"\1[REDACTED]",
        clean,
    )
    return clean[:4000]


class ProviderAPIError(RuntimeError):
    def __init__(self, provider: str, message: str, *, model: str | None = None, status_code: int | None = None, response_body: str = ""):
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.response_body = sanitize_error_body(response_body)
        safe_message = sanitize_error_body(message)
        safe_message = re.sub(r"(?i)([?&]key=)[^&\s]+", r"\1[REDACTED]", safe_message)
        detail = f"{provider} provider error"
        if status_code is not None:
            detail += f" (HTTP {status_code})"
        if safe_message:
            detail += f": {safe_message}"
        super().__init__(detail)


@dataclass
class ProviderResult:
    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_hit_input_tokens: int | None = None
    cache_miss_input_tokens: int | None = None


class AIProvider(ABC):
    """Common interface for all Noyra AI providers."""
    name: str
    model: str

    @abstractmethod
    async def complete(self, system: str, user: str, temperature: float = 0.8) -> ProviderResult:
        raise NotImplementedError
