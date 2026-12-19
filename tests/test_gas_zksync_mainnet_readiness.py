import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app import gas_networks, gas_readiness


def test_zksync_registry_uses_encrypted_readiness_gate_for_both_networks():
    mainnet = gas_networks._network_config("ETH", 324)
    testnet = gas_networks._network_config("ETH", 312)

    assert mainnet["network"] == "zkSync Era"
    assert mainnet["chain_id"] == 324
    assert mainnet["fee_model"] == "zksync"
    assert mainnet["readiness_managed"] is True
    assert testnet["network"] == "zkSync Era Testnet"
    assert testnet["chain_id"] == 312
    assert testnet["fee_model"] == "zksync"
    assert testnet["readiness_managed"] is True
    assert mainnet["rpc_url"] != testnet["rpc_url"]


def test_zksync_readiness_classifies_only_chain_324_and_312():
    assert gas_readiness.classify("ETH", 324) == ("zksync", "mainnet")
    assert gas_readiness.classify("ETH", 312) == ("zksync", "testnet")
    assert gas_readiness.classify("ETH", 300) is None
    assert gas_readiness.classify("ETH", 1) is None


def test_zksync_mainnet_uses_readiness_gate_not_legacy_global_toggle():
    network = gas_networks._network_config("ETH", 324)
    # Both legacy toggles remain false by default. The generic encrypted
    # readiness guard is authoritative and is called by the adapter lifecycle.
    gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=network)
    gas_networks._ensure_multichain_mainnet_enabled(network)


@pytest.mark.parametrize(
    "value,expected",
    [(21_000, 21_000), ("0x5208", 21_000), ("21000", 21_000)],
)
def test_zksync_positive_int_accepts_rpc_integer_encodings(value, expected):
    assert gas_networks._positive_int(value, "gas") == expected


@pytest.mark.parametrize(
    "value", [True, False, 0, -1, "0x0", "nope", None, 1.5]
)
def test_zksync_positive_int_rejects_invalid_rpc_values(value):
    with pytest.raises(gas_networks.GasNetworkError):
        gas_networks._positive_int(value, "gas")


def test_zksync_fee_quote_uses_estimate_gas_and_gas_price():
    class Eth:
        def estimate_gas(self, call):
            assert call["chainId"] == 312
            assert call["value"] == 123
            return 25_000

        @property
        def gas_price(self):
            return 100

    result = asyncio.run(
        gas_networks._zksync_fee_quote(
            SimpleNamespace(eth=Eth()),
            "0x" + "11" * 20,
            "0x" + "22" * 20,
            123,
            312,
        )
    )
    assert result == {"gas": 25_000, "gas_price": 100}


def test_zksync_quote_limits_apply_twenty_percent_buffer():
    assert gas_networks._zksync_quote_limits(
        {"gas": 25_000, "gas_price": 100}
    ) == (30_000, 120)


def test_zksync_receipt_accepts_hash_and_fee_within_quote():
    expected = "0x" + "ab" * 32
    estimate = gas_networks.NativeTransferEstimate(
        asset="ETH",
        network="zkSync Era Testnet",
        chain_id=312,
        explorer_url="https://example.invalid",
        wallet_address="0x" + "11" * 20,
        destination_address="0x" + "22" * 20,
        gas_limit=30_000,
        max_fee_per_gas=120,
        network_fee_native=Decimal("0.001"),
        network_fee_usd=Decimal("1"),
    )
    gas_networks._validate_zksync_receipt(
        {
            "transactionHash": bytes.fromhex(expected[2:]),
            "effectiveGasPrice": 110,
            "gasUsed": 29_000,
        },
        expected,
        estimate,
    )


@pytest.mark.parametrize(
    "receipt",
    [
        {"transactionHash": b"\x01" * 32, "effectiveGasPrice": 100, "gasUsed": 21_000},
        {"transactionHash": bytes.fromhex("ab" * 32), "effectiveGasPrice": 121, "gasUsed": 21_000},
        {"transactionHash": bytes.fromhex("ab" * 32), "effectiveGasPrice": 100, "gasUsed": 30_001},
        {},
    ],
)
def test_zksync_receipt_rejects_mismatch_or_quote_overrun(receipt):
    estimate = gas_networks.NativeTransferEstimate(
        asset="ETH",
        network="zkSync Era Testnet",
        chain_id=312,
        explorer_url="https://example.invalid",
        wallet_address="0x" + "11" * 20,
        destination_address="0x" + "22" * 20,
        gas_limit=30_000,
        max_fee_per_gas=120,
        network_fee_native=Decimal("0.001"),
        network_fee_usd=Decimal("1"),
    )
    with pytest.raises(gas_networks.GasNetworkError) as error:
        gas_networks._validate_zksync_receipt(
            receipt, "0x" + "ab" * 32, estimate
        )
    assert error.value.manual_review is True


def test_zksync_validation_evidence_matches_recipient_amount_and_chain():
    purchase = {
        "test_only": True,
        "status": "completed",
        "signed_persisted": True,
        "asset": "ETH",
        "chain_id": 312,
        "destination_address": "0x" + "22" * 20,
        "native_amount": Decimal("0.25"),
        "actual_network_fee_native": Decimal("0.00001"),
    }
    chain = {
        "hash": "0x" + "ab" * 32,
        "success": True,
        "sender": "0x" + "11" * 20,
        "receiver": "0x" + "22" * 20,
        "amount_native": Decimal("0.25"),
        "chain_id": 312,
        "confirmations": 12,
        "fee_native": Decimal("0.00001"),
    }
    assert gas_readiness._evidence_problems(
        purchase, chain, "0x" + "11" * 20, chain["hash"]
    ) == ""

    wrong_receiver = {**chain, "receiver": "0x" + "33" * 20}
    assert "receiver" in gas_readiness._evidence_problems(
        purchase, wrong_receiver, "0x" + "11" * 20, chain["hash"]
    )



def test_manual_zksync_mainnet_toggle_is_super_admin_only_and_skips_readiness(monkeypatch):
    calls = []

    async def fake_mutate(network, environment, action, actor, fn, *, expect_rev=None):
        calls.append((network, environment, action, actor, fn({})))

    monkeypatch.setattr(gas_readiness, "_mutate", fake_mutate)
    monkeypatch.setattr(gas_readiness, "_require_super_admin", lambda actor: int(actor))

    asyncio.run(gas_readiness.set_manual_enabled("zksync", "mainnet", 123, True))
    asyncio.run(gas_readiness.set_manual_enabled("zksync", "mainnet", 123, False))

    assert calls[0][2] == "manual_enable" and calls[0][4]["locked"] is False
    assert calls[1][2] == "manual_disable" and calls[1][4]["locked"] is True


@pytest.mark.parametrize("network,environment", [("aptos", "mainnet"), ("zksync", "testnet")])
def test_manual_toggle_is_limited_to_zksync_mainnet(monkeypatch, network, environment):
    monkeypatch.setattr(gas_readiness, "_require_super_admin", lambda actor: int(actor))
    with pytest.raises(gas_readiness.ReadinessError):
        asyncio.run(gas_readiness.set_manual_enabled(network, environment, 123, True))
