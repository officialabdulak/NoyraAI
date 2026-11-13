import pytest

from app.providers.base import ProviderAPIError, ProviderResult, sanitize_error_body


def test_provider_error_preserves_status_and_sanitizes_body():
    error = ProviderAPIError(
        "deepseek",
        "request rejected",
        status_code=402,
        response_body='{"error":"insufficient balance","authorization":"Bearer secret-token"}',
    )
    assert error.provider == "deepseek"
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
    )
    assert result.input_tokens == 120
    assert result.output_tokens == 18
    assert result.total_tokens == 138


def test_provider_result_remains_backward_compatible():
    result = ProviderResult(text="Reply", provider="deepseek", model="model")
    assert result.input_tokens is None
