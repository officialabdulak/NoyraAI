"""Read-only Injective Testnet identity probe. No signing or broadcast code lives here."""
from __future__ import annotations
import httpx

TESTNET_RPC = "https://testnet.sentry.tm.injective.network"
TESTNET_CHAIN_ID = "injective-888"
MAINNET_BROADCAST_PERMITTED = False

async def probe_testnet(*, client_factory=httpx.AsyncClient):
    """Verify the Injective Testnet chain identity using CometBFT /status."""
    try:
        async with client_factory(timeout=12.0) as client:
            response = await client.get(f"{TESTNET_RPC}/status")
            response.raise_for_status()
            payload = response.json()
        result = payload.get("result") or {}
        node = result.get("node_info") or {}
        sync = result.get("sync_info") or {}
        chain_id = str(node.get("network") or "")
        height = str(sync.get("latest_block_height") or "")
        if chain_id != TESTNET_CHAIN_ID or not height.isdigit() or int(height) <= 0:
            raise RuntimeError("Injective Testnet returned an unexpected chain identity or height.")
        return {"network": "Injective Testnet", "chain_id": chain_id, "height": int(height),
                "reachable": True, "diagnostic_mode": "read_only",
                "signing_enabled": False, "broadcast_enabled": False,
                "user_purchases_enabled": False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Injective Testnet probe failed: {type(exc).__name__}") from exc
