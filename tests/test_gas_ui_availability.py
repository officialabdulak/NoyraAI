import asyncio
from types import SimpleNamespace

from app import bot as bot_module


class FakeCallback:
    def __init__(self, telegram_id=123):
        self.from_user = SimpleNamespace(id=telegram_id)
        self.alerts = []

    async def answer(self, message=None, show_alert=False):
        self.alerts.append((message, show_alert))


def test_paused_gas_worker_keeps_both_entry_points_behind_coming_soon(monkeypatch):
    monkeypatch.setattr(bot_module, "get_settings", lambda: SimpleNamespace(
        GAS_WORKER_ENABLED=False,
        GAS_NATIVE_PURCHASES_ENABLED=True,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
    ))
    async def unexpected_role_lookup(_telegram_id):
        raise AssertionError("paused Gas gate must alert before the Neon-backed role lookup")

    monkeypatch.setattr(bot_module, "role_for", unexpected_role_lookup)

    for callback_data in ("gas:deposit", "gas:buy"):
        call = FakeCallback()
        assert asyncio.run(bot_module._gas_purchase_disabled_alert(call)) is True
        assert call.alerts == [("Noyra Gas Fee Purchase is Coming soon...", True)]


def test_super_admin_testnet_bypass_is_preserved_when_worker_is_enabled(monkeypatch):
    monkeypatch.setattr(bot_module, "get_settings", lambda: SimpleNamespace(
        GAS_WORKER_ENABLED=True,
        GAS_NATIVE_PURCHASES_ENABLED=False,
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
    ))
    monkeypatch.setattr(bot_module, "role_for", lambda _telegram_id: _role("super_admin"))
    call = FakeCallback()

    assert asyncio.run(bot_module._gas_purchase_disabled_alert(call)) is False
    assert call.alerts == []


async def _role(value):
    return value
