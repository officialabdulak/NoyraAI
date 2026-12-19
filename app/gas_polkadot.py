"""Read-only Polkadot Paseo Testnet identity probe. No signing/broadcast code."""
from __future__ import annotations
import httpx

TESTNET_RPC = "https://rpc.ibp.network/paseo"
TESTNET_CHAIN_NAME = "Paseo"
MAINNET_BROADCAST_PERMITTED = False

async def _rpc(client, method, params):
    response=await client.post(TESTNET_RPC,json={"jsonrpc":"2.0","id":1,"method":method,"params":params})
    response.raise_for_status()
    payload=response.json()
    if payload.get("error") or "result" not in payload:
        raise RuntimeError(f"Polkadot RPC {method} returned an invalid response.")
    return payload["result"]

async def probe_testnet(*, client_factory=httpx.AsyncClient):
    """Verify the endpoint is Paseo and fetch current runtime/block metadata."""
    try:
        async with client_factory(timeout=15.0) as client:
            name=str(await _rpc(client,"system_chain",[]))
            block_hash=str(await _rpc(client,"chain_getBlockHash",[]))
            runtime=await _rpc(client,"state_getRuntimeVersion",[])
        if name.strip().lower()!=TESTNET_CHAIN_NAME.lower() or not block_hash.startswith("0x") or len(block_hash)!=66:
            raise RuntimeError("Polkadot RPC returned an unexpected chain identity or block hash.")
        return {"network":"Polkadot Paseo Testnet","chain_name":name,"latest_block_hash":block_hash,
                "spec_version":int(runtime["specVersion"]),"transaction_version":int(runtime["transactionVersion"]),
                "reachable":True,"diagnostic_mode":"read_only","signing_enabled":False,
                "broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Polkadot Paseo probe failed: {type(exc).__name__}") from exc
