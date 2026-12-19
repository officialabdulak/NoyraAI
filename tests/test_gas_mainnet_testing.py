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
