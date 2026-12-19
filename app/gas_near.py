"""Read-only NEAR Testnet identity probe. No signing or broadcast code lives here."""
from __future__ import annotations
import httpx

TESTNET_RPC = "https://rpc.testnet.near.org"
TESTNET_CHAIN_ID = "testnet"
MAINNET_BROADCAST_PERMITTED = False

async def probe_testnet(*, client_factory=httpx.AsyncClient):
    """Verify NEAR Testnet via the status JSON-RPC method."""
    try:
        async with client_factory(timeout=12.0) as client:
            response = await client.post(TESTNET_RPC, json={
                "jsonrpc":"2.0","id":"noyra-readiness","method":"status","params":[]})
            response.raise_for_status()
            payload = response.json()
        result = payload.get("result") or {}
        chain_id = str(result.get("chain_id") or "")
        sync = result.get("sync_info") or {}
        height = sync.get("latest_block_height")
        if chain_id != TESTNET_CHAIN_ID or not str(height or "").isdigit() or int(height) <= 0:
            raise RuntimeError("NEAR RPC returned an unexpected chain identity or height.")
        return {"network":"NEAR Testnet","chain_id":chain_id,"height":int(height),
                "latest_block_hash":str(sync.get("latest_block_hash") or ""),
                "reachable":True,"diagnostic_mode":"read_only",
                "signing_enabled":False,"broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"NEAR Testnet probe failed: {type(exc).__name__}") from exc
