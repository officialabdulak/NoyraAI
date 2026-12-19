from types import SimpleNamespace

import pytest

from app import gas_evm_diagnostics as diagnostics
from app import gas_networks


class FakeEth:
    def __init__(self, balance=1234567890000000000):
        self.balance = balance

    def get_balance(self, address):
        return self.balance


class ReadOnlyAdapter:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []

    async def _web3(self, asset, chain_id, *, readiness_check=False):
        self.calls.append((asset, chain_id, readiness_check))
        if self.fail:
            raise RuntimeError("private RPC endpoint details must not escape")
        return SimpleNamespace(eth=FakeEth()), {
            "network": "Test EVM",
            "chain_id": chain_id,
        }


@pytest.mark.asyncio
async def test_evm_diagnostic_checks_chain_wallet_and_balance_without_write_methods(monkeypatch):
    adapter = ReadOnlyAdapter()
    monkeypatch.setattr(gas_networks, "evm_native_gas_adapter", adapter)
    monkeypatch.setattr(
        gas_networks, "_network_config",
        lambda asset, chain_id: {"network": "Test EVM", "chain_id": chain_id},
    )
    monkeypatch.setattr(
        gas_networks, "_hot_account",
        lambda config: SimpleNamespace(address="0x0000000000000000000000000000000000000001"),
    )

    result = await diagnostics._check_one("ETH", 1, "mainnet")

    assert adapter.calls == [("ETH", 1, True)]
    assert result["rpc_ok"] is True
    assert result["observed_chain_id"] == 1
    assert result["wallet_configured"] is True
    assert result["wallet_address"] == "0x0000000000000000000000000000000000000001"
    assert result["balance"] == "1.23456789"
    assert not any(hasattr(adapter, name) for name in ("sign", "broadcast", "send", "submit"))


@pytest.mark.asyncio
async def test_evm_diagnostic_reports_rpc_failure_without_leaking_endpoint(monkeypatch):
    adapter = ReadOnlyAdapter(fail=True)
    monkeypatch.setattr(gas_networks, "evm_native_gas_adapter", adapter)
    monkeypatch.setattr(
        gas_networks, "_network_config",
        lambda asset, chain_id: {"network": "Test EVM", "chain_id": chain_id},
    )

    result = await diagnostics._check_one("ETH", 1, "mainnet")

    assert result["rpc_ok"] is False
    assert result["wallet_configured"] is False
    assert "private RPC endpoint" not in result["error"]
    assert result["error"] == "RPC check failed: RuntimeError"


@pytest.mark.asyncio
async def test_evm_diagnostic_reports_missing_wallet_but_keeps_rpc_result(monkeypatch):
    adapter = ReadOnlyAdapter()
    monkeypatch.setattr(gas_networks, "evm_native_gas_adapter", adapter)
    monkeypatch.setattr(
        gas_networks, "_network_config",
        lambda asset, chain_id: {"network": "Test EVM", "chain_id": chain_id},
    )

    def missing_wallet(_config):
        raise gas_networks.GasNetworkError("The EVM Gas hot wallet is not configured.")

    monkeypatch.setattr(gas_networks, "_hot_account", missing_wallet)

    result = await diagnostics._check_one("ETH", 1, "mainnet")

    assert result["rpc_ok"] is True
    assert result["wallet_configured"] is False
    assert result["balance"] is None
    assert result["error"] == "The EVM Gas hot wallet is not configured."


def test_registered_evm_diagnostics_cover_mainnet_and_testnet_catalogue():
    entries = diagnostics._registered_networks()
    chain_ids = {chain_id for _, chain_id, _ in entries}

    assert len(entries) == len(chain_ids)
    assert {environment for _, _, environment in entries} == {"mainnet", "testnet"}
    assert {1, 56, 8453, 42161, 324, 97, 11155111, 5611, 312, 1328} <= chain_ids
