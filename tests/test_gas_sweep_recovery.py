import asyncio
import uuid
from decimal import Decimal

import pytest

import app.payments as payments_module
from app.payments import PaymentError, PaymentService


class FakePaymentPool:
    def __init__(self, intent, payment):
        self.intent = intent
        self.payment = payment

    async def fetchrow(self, sql, *args):
        if "FROM payment_intents pi" in sql:
            return dict(self.intent)
        if "SELECT * FROM payments WHERE intent_id=$1" in sql:
            return dict(self.payment)
        return None


def _gas_intent(purpose="gas"):
    return {
        "id": uuid.uuid4(),
        "telegram_id": 123,
        "status": "sweeping",
        "purpose": purpose,
        "deposit_address": "0x0000000000000000000000000000000000000001",
        "payment_method_id": 5,
        "expected_amount": Decimal("10"),
        "credits_per_usd": 0,
        "token_decimals": 6,
        "token_address": "0x0000000000000000000000000000000000000002",
        "method_symbol": "USDC",
        "chain_id": 8453,
        "rpc_url": "https://base.example",
        "explorer_url": "https://basescan.org",
    }


def _sweep_failed_payment():
    return {
        "id": 55,
        "intent_id": None,
        "telegram_id": 123,
        "status": "sweep_failed",
        "tx_hash": "balance-check:test",
        "amount": Decimal("10"),
        "credited_credits": 0,
        "sweep_tx_hash": "0xpending",
    }


def test_gas_check_retries_a_failed_treasury_sweep_without_new_payment(monkeypatch):
    intent = _gas_intent()
    payment = _sweep_failed_payment()
    fake_pool = FakePaymentPool(intent, payment)
    monkeypatch.setattr(payments_module, "pool", lambda: fake_pool)
    called = {}

    async def retry_sweep(self, payment_id):
        called["payment_id"] = payment_id
        return {
            "purpose": "gas",
            "sweep_tx_hash": "0xreconciled",
            "gas_tx_hash": None,
        }

    async def gas_balance(_telegram_id):
        return Decimal("10.0")

    monkeypatch.setattr(PaymentService, "retry_sweep", retry_sweep)
    monkeypatch.setattr(payments_module.gas_service, "get_balance", gas_balance)
    result = asyncio.run(PaymentService().check_payment(123, str(intent["id"])))

    assert result["found"] is True
    assert result["gas_balance_usd"] == "10.0"
    assert result["sweep_tx_hash"] == "0xreconciled"
    assert called["payment_id"] == 55


def test_credit_payment_sweep_does_not_use_gas_retry_path(monkeypatch):
    intent = _gas_intent(purpose="credits")
    payment = _sweep_failed_payment()
    fake_pool = FakePaymentPool(intent, payment)
    monkeypatch.setattr(payments_module, "pool", lambda: fake_pool)

    async def should_not_run(*_args, **_kwargs):
        raise AssertionError("Gas retry must not run for Credits payments.")

    monkeypatch.setattr(PaymentService, "retry_sweep", should_not_run)
    with pytest.raises(PaymentError, match="already been detected"):
        asyncio.run(PaymentService().check_payment(123, str(intent["id"])))
