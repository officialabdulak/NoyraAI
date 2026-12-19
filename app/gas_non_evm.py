from __future__ import annotations

from typing import Any

import httpx


NON_EVM_NETWORKS: dict[str, dict[str, dict[str, Any]]] = {
    "tron": {
        "mainnet": {"network": "TRON Mainnet", "rpc_url": "https://api.trongrid.io", "explorer": "https://tronscan.org"},
        "testnet": {"network": "TRON Shasta Testnet", "rpc_url": "https://api.shasta.trongrid.io", "explorer": "https://shasta.tronscan.org"},
    },
    "sui": {
        "mainnet": {"network": "Sui Mainnet", "rpc_url": "https://fullnode.mainnet.sui.io:443", "explorer": "https://suiscan.xyz/mainnet"},
        "testnet": {"network": "Sui Testnet", "rpc_url": "https://fullnode.testnet.sui.io:443", "explorer": "https://suiscan.xyz/testnet"},
    },
    "aptos": {
        "mainnet": {"network": "Aptos Mainnet", "rpc_url": "https://api.mainnet.aptoslabs.com/v1", "explorer": "https://explorer.aptoslabs.com"},
        "testnet": {"network": "Aptos Testnet", "rpc_url": "https://api.testnet.aptoslabs.com/v1", "explorer": "https://explorer.aptoslabs.com/?network=testnet"},
    },
    "near": {
        "mainnet": {"network": "NEAR Mainnet", "rpc_url": "https://rpc.mainnet.near.org", "explorer": "https://nearblocks.io"},
        "testnet": {"network": "NEAR Testnet", "rpc_url": "https://rpc.testnet.near.org", "explorer": "https://testnet.nearblocks.io"},
    },
}


def non_evm_network_config(network: str, environment: str) -> dict[str, Any]:
    key = str(network or "").strip().lower()
    mode = str(environment or "").strip().lower()
    if key not in NON_EVM_NETWORKS or mode not in {"mainnet", "testnet"}:
        raise ValueError("Unsupported non-EVM network or environment.")
    return {"network_id": key, "environment": mode, **NON_EVM_NETWORKS[key][mode]}


async def probe_non_evm_network(network: str, environment: str) -> dict[str, Any]:
    """Read-only endpoint check. This function never signs or broadcasts."""
    config = non_evm_network_config(network, environment)
    key = config["network_id"]
    url = config["rpc_url"]
    timeout = httpx.Timeout(12.0, connect=6.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        if key == "tron":
            response = await client.post(url + "/wallet/getnowblock", json={})
            response.raise_for_status()
            payload = response.json()
            block_header = payload.get("block_header") or {}
            raw_data = block_header.get("raw_data") or {}
            height = raw_data.get("number")
            block_id = str(payload.get("blockID") or "")
            if height is None or not block_id:
                raise RuntimeError("TRON RPC returned an incomplete latest-block response.")
            if len(block_id) != 64:
                raise RuntimeError("TRON RPC returned an invalid latest block ID.")
        elif key == "sui":
            response = await client.post(url, json={
                "jsonrpc": "2.0", "id": 1,
                "method": "sui_getLatestCheckpointSequenceNumber", "params": [],
            })
            response.raise_for_status()
            payload = response.json()
            if payload.get("error"):
                raise RuntimeError("Sui RPC returned an error.")
            height = payload.get("result")
            if height is None:
                raise RuntimeError("Sui RPC returned no latest checkpoint.")
        elif key == "aptos":
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
            height = payload.get("ledger_version")
            if height is None:
                raise RuntimeError("Aptos RPC returned no ledger version.")
        else:
            response = await client.post(url, json={
                "jsonrpc": "2.0", "id": "noyra-gas", "method": "status", "params": [],
            })
            response.raise_for_status()
            payload = response.json()
            if payload.get("error"):
                raise RuntimeError("NEAR RPC returned an error.")
            height = (payload.get("result") or {}).get("sync_info", {}).get("latest_block_height")
            if height is None:
                raise RuntimeError("NEAR RPC returned no latest block height.")

    result = {**config, "reachable": True, "height": str(height)}
    if key == "tron":
        result["latest_block_id"] = block_id
    return result


async def probe_tron_mainnet() -> dict[str, Any]:
    """TRON Mainnet diagnostics only; never signs, broadcasts, or enables purchases."""
    result = await probe_non_evm_network("tron", "mainnet")
    return {
        **result,
        "diagnostic_mode": "read_only",
        "signing_enabled": False,
        "broadcast_enabled": False,
        "user_purchases_enabled": False,
    }
