import asyncio

import pytest

from app import gas_non_evm


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeAsyncClient:
    def __init__(self, *, timeout):
        self.timeout = timeout
        self.url = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, *, json):
        self.url = url
        assert json == {}
        return FakeResponse({
            "blockID": "a" * 64,
            "block_header": {"raw_data": {"number": 123456}},
        })


def test_tron_mainnet_config_is_explicit():
    config = gas_non_evm.non_evm_network_config(" TRON ", " MAINNET ")
    assert config["network_id"] == "tron"
    assert config["environment"] == "mainnet"
    assert config["network"] == "TRON Mainnet"
    assert config["rpc_url"] == "https://api.trongrid.io"


def test_tron_mainnet_probe_is_read_only(monkeypatch):
    monkeypatch.setattr(gas_non_evm.httpx, "AsyncClient", FakeAsyncClient)
    result = asyncio.run(gas_non_evm.probe_tron_mainnet())

    assert result["reachable"] is True
    assert result["height"] == "123456"
    assert result["latest_block_id"] == "a" * 64
    assert result["diagnostic_mode"] == "read_only"
    assert result["signing_enabled"] is False
    assert result["broadcast_enabled"] is False
    assert result["user_purchases_enabled"] is False


def test_tron_probe_rejects_incomplete_block(monkeypatch):
    class IncompleteClient(FakeAsyncClient):
        async def post(self, url, *, json):
            return FakeResponse({"block_header": {"raw_data": {"number": 123}}})

    monkeypatch.setattr(gas_non_evm.httpx, "AsyncClient", IncompleteClient)
    with pytest.raises(RuntimeError, match="incomplete latest-block"):
        asyncio.run(gas_non_evm.probe_non_evm_network("tron", "mainnet"))



def test_tron_mainnet_wallet_inspection_is_read_only(monkeypatch):
    calls = []

    class WalletClient:
        def __init__(self, *, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, *, json):
            calls.append(url.rsplit("/", 1)[-1])
            method = url.rsplit("/", 1)[-1]
            if method == "getaccount":
                return FakeResponse({"address": "T" + "1" * 33, "balance": 2_500_000})
            if method == "getaccountresource":
                return FakeResponse({
                    "freeNetLimit": 600,
                    "freeNetUsed": 100,
                    "NetLimit": 900,
                    "NetUsed": 250,
                })
            if method == "getchainparameters":
                return FakeResponse({"chainParameter": [{"key": "getTransactionFee", "value": 1000}]})
            if method == "getnowblock":
                return FakeResponse({
                    "blockID": "b" * 64,
                    "block_header": {"raw_data": {"number": 987654}},
                })
            raise AssertionError(f"Unexpected TRON endpoint: {method}")

    monkeypatch.setattr(gas_non_evm.httpx, "AsyncClient", WalletClient)
    result = asyncio.run(gas_non_evm.inspect_tron_mainnet_wallet("01" * 32))

    assert result["wallet_address"].startswith("T")
    assert result["balance_trx"] == "2.5"
    assert result["free_bandwidth_available"] == 500
    assert result["staked_bandwidth_available"] == 650
    assert result["transaction_fee_sun_per_bandwidth"] == 1000
    assert result["latest_block_height"] == "987654"
    assert result["signing_enabled"] is False
    assert result["broadcast_enabled"] is False
    assert result["user_purchases_enabled"] is False
    assert "getaccount" in calls
    assert "getaccountresource" in calls
    assert "getchainparameters" in calls
    assert "getnowblock" in calls
    assert not any("send" in method.lower() or "broadcast" in method.lower() for method in calls)



def test_mainnet_broadcasts_are_hard_locked_for_evm_solana_and_ton(monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace
    from app import gas_networks, gas_ton

    locked_settings = SimpleNamespace(
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=False,
        GAS_MAINNET_BROADCAST_ENABLED=False,
        GAS_MULTICHAIN_MAINNET_ENABLED=True,
        SOLANA_MAINNET_RPC_URL="https://api.mainnet-beta.solana.com",
        SOLANA_DEVNET_RPC_URL="https://api.devnet.solana.com",
    )
    monkeypatch.setattr(gas_networks, "get_settings", lambda: locked_settings)
    monkeypatch.setattr(gas_ton, "get_settings", lambda: locked_settings)

    async def persist(_tx_hash, _encrypted):
        raise AssertionError("A locked mainnet transfer must not persist or broadcast.")

    evm_estimate = gas_networks.NativeTransferEstimate(
        asset="ETH", network="Ethereum", chain_id=1,
        explorer_url="https://etherscan.io",
        wallet_address="0x0000000000000000000000000000000000000001",
        destination_address="0x0000000000000000000000000000000000000002",
        gas_limit=21000, max_fee_per_gas=1,
        network_fee_native=Decimal("0.000021"),
        network_fee_usd=Decimal("0.01"),
    )
    sol_estimate = gas_networks.NativeTransferEstimate(
        asset="SOL", network="Solana", chain_id=1,
        explorer_url="https://explorer.solana.com",
        wallet_address="solana-wallet", destination_address="solana-destination",
        gas_limit=1, max_fee_per_gas=5000,
        network_fee_native=Decimal("0.000005"),
        network_fee_usd=Decimal("0.001"),
    )
    ton_estimate = gas_networks.NativeTransferEstimate(
        asset="TON", network="TON Mainnet", chain_id=-239,
        explorer_url="https://tonviewer.com/transaction",
        wallet_address="ton-wallet", destination_address="ton-destination",
        gas_limit=1, max_fee_per_gas=10000000,
        network_fee_native=Decimal("0.01"),
        network_fee_usd=Decimal("0.01"),
    )

    with pytest.raises(gas_networks.GasNetworkError, match="Mainnet broadcasts are locked"):
        asyncio.run(gas_networks.evm_native_gas_adapter.broadcast_transfer(
            "ETH", evm_estimate.destination_address, Decimal("1"), evm_estimate,
            persist_before_broadcast=persist,
        ))
    with pytest.raises(gas_networks.GasNetworkError, match="Mainnet broadcasts are locked"):
        asyncio.run(gas_networks.SolanaNativeGasAdapter().broadcast_transfer(
            "SOL", sol_estimate.destination_address, Decimal("1"), sol_estimate,
            persist_before_broadcast=persist,
        ))
    with pytest.raises(gas_networks.GasNetworkError, match="Mainnet broadcasts are locked"):
        asyncio.run(gas_networks.native_gas_adapter.ton.broadcast_transfer(
            "TON", ton_estimate.destination_address, Decimal("1"), ton_estimate,
            persist_before_broadcast=persist,
        ))
