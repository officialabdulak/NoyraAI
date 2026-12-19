import asyncio
from app import gas_cosmos
class R:
 def raise_for_status(self): pass
 def json(self): return {"result":{"node_info":{"network":"theta-testnet-001"},"sync_info":{"latest_block_height":"10"}}}
class C:
 def __init__(self,*,timeout): pass
 async def __aenter__(self): return self
 async def __aexit__(self,*a): pass
 async def get(self,url): return R()
def test_cosmos_theta_probe_read_only():
 r=asyncio.run(gas_cosmos.probe_testnet(client_factory=C))
 assert r["chain_id"]=="theta-testnet-001" and r["broadcast_enabled"] is False
