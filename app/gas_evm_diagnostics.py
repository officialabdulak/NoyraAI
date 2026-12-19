"""Read-only diagnostics for every registered EVM Gas network.

This module only calls JSON-RPC read methods. It never estimates a transfer,
constructs a transaction, signs, broadcasts, or changes runtime settings.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from . import gas_networks


WEI_PER_NATIVE = Decimal(10) ** 18


def _registered_networks() -> list[tuple[str, int, str]]:
    """Return the explicit EVM catalogue, including supported testnets."""
    entries: list[tuple[str, int, str]] = []
    for asset, config in gas_networks._NETWORKS.items():
        entries.append((asset, int(config["chain_id"]), "mainnet"))
    for chain_id, config in gas_networks._EXTRA_EVM_NETWORKS.items():
        entries.append((str(config["asset"]), int(chain_id), "mainnet"))
    entries.extend([
        ("ETH", 11155111, "testnet"),
        ("BNB", 97, "testnet"),
    ])
    for chain_id, config in gas_networks._EVM_TESTNET_NETWORKS.items():
        entries.append((str(config["asset"]), int(chain_id), "testnet"))
    # Preserve registry order while avoiding accidental duplicate chain IDs.
    unique: dict[int, tuple[str, int, str]] = {}
    for entry in entries:
        unique.setdefault(entry[1], entry)
    return list(unique.values())


async def _check_one(asset: str, chain_id: int, environment: str) -> dict[str, Any]:
    config = gas_networks._network_config(asset, chain_id)
    if not config:
        return {
            "network": "Unknown EVM network",
            "asset": asset,
            "chain_id": chain_id,
            "environment": environment,
            "rpc_ok": False,
            "wallet_configured": False,
            "error": "Network registry entry is unavailable.",
        }

    result: dict[str, Any] = {
        "network": str(config["network"]),
        "asset": asset,
        "chain_id": chain_id,
        "environment": environment,
        "rpc_ok": False,
        "wallet_configured": False,
        "wallet_address": None,
        "balance": None,
        "error": None,
    }
    try:
        # readiness_check=True deliberately bypasses purchase locks only for
        # this read-only probe. _web3 performs chain-ID and latest-block checks.
        w3, resolved = await gas_networks.evm_native_gas_adapter._web3(
            asset, chain_id, readiness_check=True
        )
        result["rpc_ok"] = True
        result["observed_chain_id"] = int(resolved["chain_id"])
        try:
            account = gas_networks._hot_account(resolved)
            result["wallet_configured"] = True
            result["wallet_address"] = account.address
            balance_wei = await asyncio.to_thread(w3.eth.get_balance, account.address)
            result["balance"] = format(
                (Decimal(int(balance_wei)) / WEI_PER_NATIVE).quantize(Decimal("0.00000001")),
                "f",
            )
        except gas_networks.GasNetworkError as exc:
            result["error"] = str(exc)
        except Exception as exc:
            result["error"] = "Wallet balance read failed: " + type(exc).__name__
    except Exception as exc:
        # Do not return endpoint URLs, request payloads, credentials or tracebacks.
        result["error"] = "RPC check failed: " + type(exc).__name__
    return result


async def run_evm_readonly_diagnostics(*, concurrency: int = 5) -> list[dict[str, Any]]:
    """Check RPC chain identity, wallet derivation and native balance for all EVM entries."""
    semaphore = asyncio.Semaphore(max(1, min(int(concurrency), 10)))

    async def limited(entry: tuple[str, int, str]) -> dict[str, Any]:
        async with semaphore:
            return await _check_one(*entry)

    return await asyncio.gather(*(limited(entry) for entry in _registered_networks()))
