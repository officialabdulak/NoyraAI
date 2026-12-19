import asyncio
from app import gas_injective
class R:
 def raise_for_status(self): pass
 def json(self): return {"result":{"node_info":{"network":"injective-888"},"sync_info":{"latest_block_height":"5"}}}
class C:
 def __init__(self,*,timeout): pass
 async def __aenter__(self): return self
 async def __aexit__(self,*a): pass
 async def get(self,url): return R()
def test_injective_probe_read_only():
 r=asyncio.run(gas_injective.probe_testnet(client_factory=C))
 assert r["chain_id"]=="injective-888" and r["broadcast_enabled"] is False
