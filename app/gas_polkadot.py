"""Read-only Polkadot Paseo Testnet probe; transfers remain disabled."""
import httpx
TESTNET_RPC="https://rpc.ibp.network/paseo"
MAINNET_BROADCAST_PERMITTED=False
async def _rpc(client,method):
 r=await client.post(TESTNET_RPC,json={"jsonrpc":"2.0","id":1,"method":method,"params":[]}); r.raise_for_status(); p=r.json()
 if p.get("error") or "result" not in p: raise RuntimeError(f"Invalid Paseo RPC response: {method}")
 return p["result"]
async def probe_testnet(*,client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=15.0) as client:
            name=str(await _rpc(client,"system_chain")); block=str(await _rpc(client,"chain_getBlockHash")); runtime=await _rpc(client,"state_getRuntimeVersion")
        if name.lower()!="paseo" or len(block)!=66 or not block.startswith("0x"): raise RuntimeError("Unexpected Polkadot chain identity or block hash.")
        return {"chain_name":name,"latest_block_hash":block,"spec_version":int(runtime["specVersion"]),"transaction_version":int(runtime["transactionVersion"]),"reachable":True,"signing_enabled":False,"broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError: raise
    except Exception as exc: raise RuntimeError(f"Polkadot Paseo probe failed: {type(exc).__name__}") from exc
