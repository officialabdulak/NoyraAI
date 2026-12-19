"""Read-only Cardano Preprod probe; transfers remain disabled."""
import httpx
PREPROD_API="https://preprod.koios.rest/api/v1"
PREPROD_NETWORK_MAGIC=1
MAINNET_BROADCAST_PERMITTED=False
async def probe_testnet(*,client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=15.0) as client:
            a=await client.get(f"{PREPROD_API}/genesis"); a.raise_for_status(); genesis=a.json()
            b=await client.get(f"{PREPROD_API}/tip"); b.raise_for_status(); tip=b.json()
        genesis=genesis[0] if isinstance(genesis,list) else genesis
        tip=tip[0] if isinstance(tip,list) else tip
        magic=int(genesis.get("network_magic",-1)); block=int(tip.get("block_no",0))
        if magic!=1 or block<=0: raise RuntimeError("Unexpected Cardano network magic or tip.")
        return {"network_magic":magic,"block":block,"reachable":True,"signing_enabled":False,"broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError: raise
    except Exception as exc: raise RuntimeError(f"Cardano Preprod probe failed: {type(exc).__name__}") from exc
