import asyncio
from unittest.mock import AsyncMock

from app import main as main_module


def test_startup_preserves_saved_super_admin_credits_rate(monkeypatch):
    original = main_module.settings.PAYSTACK_NGN_PER_USD
    get_saved = AsyncMock(return_value="1725.50")
    set_saved = AsyncMock()
    monkeypatch.setattr(main_module, "get_encrypted_setting", get_saved)
    monkeypatch.setattr(main_module, "set_encrypted_setting", set_saved)

    try:
        result = asyncio.run(main_module._ensure_default_credits_usd_rate())
        assert result == "1725.50"
        assert main_module.settings.PAYSTACK_NGN_PER_USD == "1725.50"
        set_saved.assert_not_awaited()
    finally:
        main_module.settings.__dict__["PAYSTACK_NGN_PER_USD"] = original


def test_startup_seeds_default_only_when_no_saved_credits_rate(monkeypatch):
    get_saved = AsyncMock(return_value=None)
    set_saved = AsyncMock()
    monkeypatch.setattr(main_module, "get_encrypted_setting", get_saved)
    monkeypatch.setattr(main_module, "set_encrypted_setting", set_saved)

    result = asyncio.run(main_module._ensure_default_credits_usd_rate())

    assert result == "1500"
    set_saved.assert_awaited_once_with("PAYSTACK_NGN_PER_USD", "1500")


def test_startup_does_not_force_legacy_rate_to_1500():
    import inspect

    source = inspect.getsource(main_module.lifespan)
    assert "Decimal(\"1450\")" not in source
    assert "Migrated Paystack NGN/USD rate from 1450 to 1500" not in source
