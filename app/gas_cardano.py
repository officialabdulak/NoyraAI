"""Read-only Cardano Preprod identity probe using Koios. No signing/broadcast code."""
from __future__ import annotations
import httpx

PREPROD_API = "https://preprod.koios.rest/api/v1"
PREPROD_NETWORK_MAGIC = 1
MAINNET_BROADCAST_PERMITTED = False

async def probe_testnet(*, client_factory=httpx.AsyncClient):
    """Read Cardano Preprod genesis parameters and tip; reject other networks."""
    try:
        async with client_factory(timeout=15.0) as client:
            genesis_response = await client.get(f"{PREPROD_API}/genesis")
            genesis_response.raise_for_status()
            genesis = genesis_response.json()
            tip_response = await client.get(f"{PREPROD_API}/tip")
            tip_response.raise_for_status()
            tip = tip_response.json()
        genesis = genesis[0] if isinstance(genesis,list) and genesis else genesis
        tip = tip[0] if isinstance(tip,list) and tip else tip
        magic = int(genesis.get("network_magic", -1))
        block = int(tip.get("block_no", 0))
        if magic != PREPROD_NETWORK_MAGIC or block <= 0:
            raise RuntimeError("Cardano RPC returned an unexpected network magic or tip.")
        return {"network":"Cardano Preprod","network_magic":magic,"block":block,
                "reachable":True,"diagnostic_mode":"read_only",
                "signing_enabled":False,"broadcast_enabled":False,"user_purchases_enabled":False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Cardano Preprod probe failed: {type(exc).__name__}") from exc
