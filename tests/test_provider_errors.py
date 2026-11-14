import pytest

from app.providers.base import ProviderAPIError, ProviderResult, sanitize_error_body


def test_provider_error_preserves_status_and_sanitizes_body():
    error = ProviderAPIError(
        "deepseek",
        "request rejected",
        model="deepseek-v4-flash",
        status_code=402,
        response_body='{"error":"insufficient balance","authorization":"Bearer secret-token"}',
    )
    assert error.provider == "deepseek"
    assert error.model == "deepseek-v4-flash"
    assert error.status_code == 402
    assert "secret-token" not in error.response_body
    assert "[REDACTED]" in error.response_body


def test_provider_error_sanitizes_explicit_api_key():
    body = sanitize_error_body('{"api_key":"abc123","message":"denied"}', ("abc123",))
    assert "abc123" not in body
    assert "[REDACTED]" in body


def test_provider_result_supports_optional_usage_metadata():
    result = ProviderResult(
        text="A real reply.",
        provider="deepseek",
        model="deepseek-v4-flash",
        input_tokens=120,
        output_tokens=18,
        total_tokens=138,
        cache_hit_input_tokens=80,
        cache_miss_input_tokens=40,
    )
    assert result.input_tokens == 120
    assert result.output_tokens == 18
    assert result.total_tokens == 138
    assert result.cache_hit_input_tokens == 80
    assert result.cache_miss_input_tokens == 40


def test_provider_result_remains_backward_compatible():
    result = ProviderResult(text="Reply", provider="deepseek", model="model")
    assert result.input_tokens is None

from types import SimpleNamespace
from decimal import Decimal

import app.repository as repository


def test_model_cost_estimate_uses_only_explicit_rates(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(
            MODEL_PRICING_JSON='{"test-model":{"input_per_million_usd":1.5,"output_per_million_usd":3.0}}'
        ),
    )
    assert repository._model_cost_usd("test-model", 1_000_000, 500_000) == Decimal("3.0")


def test_model_cost_is_unavailable_for_unconfigured_model(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(MODEL_PRICING_JSON="{}"),
    )
    assert repository._model_cost_usd("unknown-model", 100, 50) is None


def test_model_cost_is_unavailable_when_provider_returns_no_usage(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(
            MODEL_PRICING_JSON='{"test-model":{"input_per_million_usd":1.5,"output_per_million_usd":3.0}}'
        ),
    )
    assert repository._model_cost_usd("test-model", None, None) is None


def test_model_cost_is_unavailable_with_partial_usage(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(
            MODEL_PRICING_JSON='{"test-model":{"input_per_million_usd":1.5,"output_per_million_usd":3.0}}'
        ),
    )
    assert repository._model_cost_usd("test-model", 100, None) is None



def test_deepseek_flash_pricing_uses_off_peak_and_peak_rates(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(MODEL_PRICING_JSON="{}"),
    )
    off_peak = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)  # Saturday
    peak = datetime(2026, 11, 13, 2, 0, tzinfo=timezone.utc)  # Friday
    assert repository._model_cost_usd(
        "deepseek-v4-flash", 1_000_000, 1_000_000, at=off_peak
    ) == Decimal("0.75")
    assert repository._model_cost_usd(
        "deepseek-v4-flash", 1_000_000, 1_000_000, at=peak
    ) == Decimal("1.50")


def test_deepseek_legacy_model_alias_is_priced(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(MODEL_PRICING_JSON="{}"),
    )
    cost = repository._model_cost_usd(
        "deepseek/deepseek-v4-flash",
        1_000_000,
        0,
        at=datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc),
    )
    assert cost == Decimal("0.15")



def test_deepseek_flash_cost_uses_reported_cache_hits(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(MODEL_PRICING_JSON="{}"),
    )
    cost = repository._model_cost_usd(
        "deepseek-v4-flash",
        1_000_000,
        0,
        cache_hit_input_tokens=500_000,
        at=datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc),
    )
    # 500K misses at $0.15/M + 500K hits at $0.003/M.
    assert cost == Decimal("0.0765")


def test_custom_model_can_define_cache_hit_rate(monkeypatch):
    monkeypatch.setattr(
        repository,
        "get_settings",
        lambda: SimpleNamespace(
            MODEL_PRICING_JSON='{"test-model":{"input_per_million_usd":1.5,"cache_hit_input_per_million_usd":0.1,"output_per_million_usd":3.0}}'
        ),
    )
    cost = repository._model_cost_usd(
        "test-model", 1_000_000, 0, cache_hit_input_tokens=500_000
    )
    assert cost == Decimal("0.8")
