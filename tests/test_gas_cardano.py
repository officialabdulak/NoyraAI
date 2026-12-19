import asyncio
from app import gas_cardano
class R:
 def __init__(self,v): self.v=v
 def raise_for_status(self): pass
 def json(self): return self.v
class C:
 def __init__(self,*,timeout): pass
 async def __aenter__(self): return self
 async def __aexit__(self,*a): pass
 async def get(self,url): return R([{"network_magic":1}] if url.endswith("/genesis") else [{"block_no":9}])
def test_cardano_preprod_probe_read_only():
 r=asyncio.run(gas_cardano.probe_testnet(client_factory=C))
 assert r["network_magic"]==1 and r["broadcast_enabled"] is False
