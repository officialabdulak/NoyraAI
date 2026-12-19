import asyncio
from app import gas_near
class R:
 def raise_for_status(self): pass
 def json(self): return {"result":{"chain_id":"testnet","sync_info":{"latest_block_height":"8"}}}
class C:
 def __init__(self,*,timeout): pass
 async def __aenter__(self): return self
 async def __aexit__(self,*a): pass
 async def post(self,*a,**k): return R()
def test_near_probe_read_only():
 r=asyncio.run(gas_near.probe_testnet(client_factory=C))
 assert r["chain_id"]=="testnet" and r["broadcast_enabled"] is False
