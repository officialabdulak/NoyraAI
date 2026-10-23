from __future__ import annotations

from .base import AIProvider
from .openai_compatible import OpenAICompatibleProvider
from .anthropic import AnthropicProvider
from .gemini import GeminiProvider
from ..config import get_settings


SUPPORTED_PROVIDERS = {
    "deepseek",
    "openai",
    "xai",
    "grok",
    "anthropic",
    "claude",
    "gemini",
}


def _require(
    value: str | None,
    *,
    provider: str,
    field: str,
) -> str:
    clean = (value or "").strip()

    if not clean:
        raise RuntimeError(
            f"{provider} provider is selected but {field} is not configured"
        )

    return clean


def build_provider(
    name: str,
) -> AIProvider:
    """
    Build one configured AI provider.

    Generator and judge providers are selected independently elsewhere,
    so Korvex Reply can use combinations such as:

        generator = DeepSeek
        judge     = OpenAI

    without changing this factory.
    """
    settings = get_settings()

    provider = (
        name
        or ""
    ).strip().lower()

    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported AI provider: {provider or '(empty)'}"
        )

    if provider == "deepseek":
        api_key = _require(
            settings.DEEPSEEK_API_KEY,
            provider="DeepSeek",
            field="DEEPSEEK_API_KEY",
        )

        base_url = _require(
            settings.DEEPSEEK_BASE_URL,
            provider="DeepSeek",
            field="DEEPSEEK_BASE_URL",
        ).rstrip("/")

        model = _require(
            settings.DEEPSEEK_MODEL,
            provider="DeepSeek",
            field="DEEPSEEK_MODEL",
        )

        return OpenAICompatibleProvider(
            name="deepseek",
            api_key=api_key,
            base_url=base_url,
            model=model,
            extra_body={
                "thinking": {
                    "type": (
                        "enabled"
                        if settings.DEEPSEEK_THINKING_ENABLED
                        else "disabled"
                    )
                }
            },
        )

    if provider == "openai":
        return OpenAICompatibleProvider(
            name="openai",
            api_key=_require(
                settings.OPENAI_API_KEY,
                provider="OpenAI",
                field="OPENAI_API_KEY",
            ),
            base_url=_require(
                settings.OPENAI_BASE_URL,
                provider="OpenAI",
                field="OPENAI_BASE_URL",
            ).rstrip("/"),
            model=_require(
                settings.OPENAI_MODEL,
                provider="OpenAI",
                field="OPENAI_MODEL",
            ),
        )

    if provider in {
        "xai",
        "grok",
    }:
        return OpenAICompatibleProvider(
            name="xai",
            api_key=_require(
                settings.XAI_API_KEY,
                provider="xAI",
                field="XAI_API_KEY",
            ),
            base_url=_require(
                settings.XAI_BASE_URL,
                provider="xAI",
                field="XAI_BASE_URL",
            ).rstrip("/"),
            model=_require(
                settings.XAI_MODEL,
                provider="xAI",
                field="XAI_MODEL",
            ),
        )

    if provider in {
        "anthropic",
        "claude",
    }:
        return AnthropicProvider(
            _require(
                settings.ANTHROPIC_API_KEY,
                provider="Anthropic",
                field="ANTHROPIC_API_KEY",
            ),
            _require(
                settings.ANTHROPIC_BASE_URL,
                provider="Anthropic",
                field="ANTHROPIC_BASE_URL",
            ).rstrip("/"),
            _require(
                settings.ANTHROPIC_MODEL,
                provider="Anthropic",
                field="ANTHROPIC_MODEL",
            ),
        )

    if provider == "gemini":
        return GeminiProvider(
            _require(
                settings.GEMINI_API_KEY,
                provider="Gemini",
                field="GEMINI_API_KEY",
            ),
            _require(
                settings.GEMINI_BASE_URL,
                provider="Gemini",
                field="GEMINI_BASE_URL",
            ).rstrip("/"),
            _require(
                settings.GEMINI_MODEL,
                provider="Gemini",
                field="GEMINI_MODEL",
            ),
        )

    # Defensive fallback. The provider is validated above, so this
    # should never be reached.
    raise ValueError(
        f"Unsupported AI provider: {provider}"
    )
