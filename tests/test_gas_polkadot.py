import asyncio
from app import gas_polkadot
class R:
 def __init__(self,v): self.v=v
 def raise_for_status(self): pass
 def json(self): return {"result":self.v}
class C:
 def __init__(self,*,timeout): pass
 async def __aenter__(self): return self
 async def __aexit__(self,*a): pass
 async def post(self,url,*,json):
  m=json["method"]
  return R({"system_chain":"Paseo","chain_getBlockHash":"0x"+"a"*64,"state_getRuntimeVersion":{"specVersion":1,"transactionVersion":1}}[m])
def test_paseo_probe_read_only():
 r=asyncio.run(gas_polkadot.probe_testnet(client_factory=C))
 assert r["chain_name"]=="Paseo" and r["broadcast_enabled"] is False
