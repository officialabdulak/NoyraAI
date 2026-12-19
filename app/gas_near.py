"""Read-only NEAR Testnet probe; transfers remain disabled."""
import httpx
TESTNET_RPC="https://rpc.testnet.near.org"
MAINNET_BROADCAST_PERMITTED=False
async def probe_testnet(*,client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=12.0) as client:
            response=await client.post(TESTNET_RPC,json={"jsonrpc":"2.0","id":"noyra","method":"status","params":[]})
            response.raise_for_status(); payload=response.json()
        result=payload.get("result") or {}; sync=result.get("sync_info") or {}
        chain=str(result.get("chain_id") or ""); height=str(sync.get("latest_block_height") or "")
        if chain!="testnet" or not height.isdigit() or int(height)<=0: raise RuntimeError("Unexpected NEAR network identity or height.")
        return {"chain_id":chain,"height":int(height),"reachable":True,"signing_enabled":False,"broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError: raise
    except Exception as exc: raise RuntimeError(f"NEAR Testnet probe failed: {type(exc).__name__}") from exc
