import asyncio
import pytest

from app import gas_networks, gas_readiness

def test_zksync_mainnet_and_testnet_registry_are_distinct_and_locked():
    mainnet=gas_networks._network_config("ETH",324)
    testnet=gas_networks._network_config("ETH",312)
    assert mainnet["network"]=="zkSync Era"
    assert mainnet["chain_id"]==324 and mainnet["fee_model"]=="zksync"
    assert testnet["network"]=="zkSync Era Testnet"
    assert testnet["chain_id"]==312 and testnet["fee_model"]=="zksync"
    assert mainnet["rpc_url"] != testnet["rpc_url"]

def test_zksync_readiness_classifies_only_the_two_expected_chain_ids():
    assert gas_readiness.classify("ETH",324)==("zksync","mainnet")
    assert gas_readiness.classify("ETH",312)==("zksync","testnet")
    assert gas_readiness.classify("ETH",300) is None
    assert gas_readiness.classify("ETH",1) is None

def test_zksync_mainnet_broadcast_setting_defaults_fail_closed():
    import inspect
    source=inspect.getsource(gas_networks._ensure_mainnet_broadcast_unlocked)
    assert "GAS_MAINNET_BROADCAST_ENABLED" in source
    assert "No real transaction was sent" in source


from decimal import Decimal
from types import SimpleNamespace

from app.gas_networks import (
    GasNetworkError,
    NativeTransferEstimate,
    _positive_int,
    _validate_zksync_receipt,
    _zksync_fee_quote,
    _zksync_quote_limits,
)


def _estimate(*, gas_limit=30_000, max_fee=120):
    return NativeTransferEstimate(
        asset="ETH", network="zkSync Era Testnet", chain_id=312,
        explorer_url="https://example.invalid", wallet_address="0x" + "11" * 20,
        destination_address="0x" + "22" * 20, gas_limit=gas_limit,
        max_fee_per_gas=max_fee, network_fee_native=Decimal("0.001"),
        network_fee_usd=Decimal("1"),
    )


@pytest.mark.parametrize("value,expected", [(21_000, 21_000), ("0x5208", 21_000), ("21000", 21_000)])
def test_zksync_positive_int_accepts_rpc_integer_encodings(value, expected):
    assert _positive_int(value, "gas") == expected


@pytest.mark.parametrize("value", [True, False, 0, -1, "0x0", "nope", None, 1.5])
def test_zksync_positive_int_rejects_invalid_rpc_values(value):
    with pytest.raises(GasNetworkError):
        _positive_int(value, "gas")


def test_zksync_fee_quote_uses_estimate_gas_and_gas_price():
    class Eth:
        def estimate_gas(self, call):
            assert call["chainId"] == 312
            assert call["value"] == 123
            return 25_000
        @property
        def gas_price(self):
            return 100

    result = asyncio.run(_zksync_fee_quote(
        SimpleNamespace(eth=Eth()), "0x" + "11" * 20, "0x" + "22" * 20, 123, 312
    ))
    assert result == {"gas": 25_000, "gas_price": 100}


def test_zksync_quote_limits_apply_twenty_percent_buffer():
    assert _zksync_quote_limits({"gas": 25_000, "gas_price": 100}) == (30_000, 120)


def test_zksync_receipt_accepts_hash_and_fee_within_quote():
    expected = "0x" + "ab" * 32
    _validate_zksync_receipt(
        {"transactionHash": bytes.fromhex(expected[2:]), "effectiveGasPrice": 110, "gasUsed": 29_000},
        expected, _estimate(),
    )


@pytest.mark.parametrize("receipt,expected_hash,estimate", [
    ({"transactionHash": b"\x01" * 32, "effectiveGasPrice": 100, "gasUsed": 21_000},
     "0x" + "ab" * 32, _estimate()),
    ({"transactionHash": bytes.fromhex("ab" * 32), "effectiveGasPrice": 121, "gasUsed": 21_000},
     "0x" + "ab" * 32, _estimate()),
    ({"transactionHash": bytes.fromhex("ab" * 32), "effectiveGasPrice": 100, "gasUsed": 30_001},
     "0x" + "ab" * 32, _estimate()),
    ({}, "0x" + "ab" * 32, _estimate()),
])
def test_zksync_receipt_rejects_mismatch_or_quote_overrun(receipt, expected_hash, estimate):
    with pytest.raises(GasNetworkError) as error:
        _validate_zksync_receipt(receipt, expected_hash, estimate)
    assert error.value.manual_review is True
