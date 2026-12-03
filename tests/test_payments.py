import asyncio
import os
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

import pytest

from app.payments import DEFAULT_METHODS, PaymentError, PaymentService, credits_for_deposit, referral_commission_due
from app.repository import launch_reward_for_position


def test_default_payment_methods_are_known_evm_stablecoins():
    expected_decimals = {
        "usdc_base": 6,
        "usdc_arbitrum": 6,
        "usdc_ethereum": 6,
        "usdt_ethereum": 6,
        "usdt_bnb": 18,
        "usdc_bnb": 18,
        "usdt_arbitrum": 6,
        "usdt_polygon": 6,
    }
    assert {method["code"] for method in DEFAULT_METHODS} == set(expected_decimals)
    assert all(method["token_symbol"] in {"USDC", "USDT"} for method in DEFAULT_METHODS)
    assert {method["code"]: method["token_decimals"] for method in DEFAULT_METHODS} == expected_decimals
    assert all(method["rpc_url"].startswith("https://") for method in DEFAULT_METHODS)
    arb_usdt0 = next(method for method in DEFAULT_METHODS if method["code"] == "usdt_arbitrum")
    assert arb_usdt0["token_address"].lower() == "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9"
    assert arb_usdt0["token_decimals"] == 6
    assert "USDT0" in arb_usdt0["display_name"]


def test_custom_volatile_tokens_are_rejected_before_database_access():
    service = PaymentService()
    with pytest.raises(PaymentError, match="USD-pegged stablecoins"):
        asyncio.run(service.add_custom_method(
            code="volatile",
            display_name="Volatile token",
            network_name="Base",
            chain_id=8453,
            rpc_url="https://mainnet.base.org",
            explorer_url="https://basescan.org",
            token_symbol="ABC",
            token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            token_decimals=6,
        ))


def test_custom_method_rejects_invalid_decimals_before_database_access():
    service = PaymentService()
    with pytest.raises(PaymentError, match="decimals"):
        asyncio.run(service.add_custom_method(
            code="bad_decimals",
            display_name="USDC",
            network_name="Base",
            chain_id=8453,
            rpc_url="https://mainnet.base.org",
            explorer_url="https://basescan.org",
            token_symbol="USDC",
            token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            token_decimals=99,
        ))


def test_overpayment_credits_are_based_on_actual_confirmed_deposit():
    assert credits_for_deposit(Decimal("1.00"), 1000) == 1000
    assert credits_for_deposit(Decimal("1.05"), 1000) == 1050
    assert credits_for_deposit(Decimal("1.10"), 1000) == 1100


def test_fractional_credit_remainders_are_rounded_down():
    assert credits_for_deposit(Decimal("0.0019"), 1000) == 1
    assert credits_for_deposit(Decimal("0.0009"), 1000) == 0


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        (1, 100),
        (50, 100),
        (51, 100),
        (100, 100),
        (101, 100),
        (200, 100),
        (201, 100),
    ],
)
def test_signup_trial_reward_is_100_credits(position, expected):
    assert launch_reward_for_position(position) == expected


@pytest.mark.parametrize(
    ("purchased_before", "commission_before", "purchase_credits", "expected_commission"),
    [
        (0, 0, 1000, 50),
        (0, 0, 500, 25),
        (0, 0, 100, 5),
        (0, 0, 19, 0),
        (10, 0, 10, 1),
        (19, 0, 1, 1),
        (1000, 50, 500, 25),
        (1500, 75, 0, 0),
    ],
)
def test_referral_commission_accumulates_fractional_credits(
    purchased_before, commission_before, purchase_credits, expected_commission
):
    assert referral_commission_due(
        purchased_before, commission_before, purchase_credits
    ) == expected_commission
