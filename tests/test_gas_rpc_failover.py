import asyncio

from app import gas_networks


def test_arbitrum_rpc_fallbacks_are_configured_in_preferred_order(monkeypatch):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: type("Settings", (), {"GAS_NATIVE_PURCHASES_TESTNET_ONLY": False})(),
    )
    config = gas_networks._network_config("ETH", 42161)
    assert config["rpc_url"] == "https://arb1.arbitrum.io/rpc"
    assert config["rpc_fallback_urls"] == [
        "https://public.1rpc.io/arb",
        "https://arbitrum.drpc.org",
        "https://arbitrum-one-rpc.publicnode.com",
    ]


def test_web3_uses_next_arbitrum_rpc_when_first_endpoint_rejects_reads(monkeypatch):
    urls = []

    class FakeEth:
        chain_id = 42161
        def __init__(self, provider):
            self.provider = provider
        def get_block(self, _block):
            if self.provider.endswith("arb1.arbitrum.io/rpc"):
                raise RuntimeError("HTTP 403 Forbidden")
            return {"number": 123}

    class FakeWeb3:
        HTTPProvider = staticmethod(lambda url, **_kwargs: url)
        def __init__(self, provider):
            urls.append(provider)
            self.eth = FakeEth(provider)
            self.middleware_onion = type("Middleware", (), {"inject": lambda *_args, **_kwargs: None})()
        def is_connected(self):
            return True

    monkeypatch.setattr(gas_networks, "Web3", FakeWeb3)

    async def immediate_to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)
    monkeypatch.setattr(gas_networks.asyncio, "to_thread", immediate_to_thread)

    web3, network = asyncio.run(gas_networks.evm_native_gas_adapter._web3("ETH", 42161))
    assert network["chain_id"] == 42161
    assert web3.eth.provider == "https://public.1rpc.io/arb"
    assert urls[:2] == ["https://arb1.arbitrum.io/rpc", "https://public.1rpc.io/arb"]
