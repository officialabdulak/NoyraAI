from types import SimpleNamespace

import pytest

from app import gas_networks


EXTRA_EVM_NETWORKS = [
    (8453, "ETH", "Base"),
    (42161, "ETH", "Arbitrum One"),
    (10, "ETH", "Optimism"),
    (137, "POL", "Polygon PoS"),
    (43114, "AVAX", "Avalanche C-Chain"),
    (42220, "CELO", "Celo"),
    (100, "XDAI", "Gnosis"),
    (5000, "MNT", "Mantle"),
    (59144, "ETH", "Linea"),
    (534352, "ETH", "Scroll"),
    (34443, "ETH", "Mode"),
    (81457, "ETH", "Blast"),
    (146, "S", "Sonic"),
    (324, "ETH", "zkSync Era"),
]


@pytest.mark.parametrize(("chain_id", "asset", "network_name"), EXTRA_EVM_NETWORKS)
def test_extra_evm_network_config_includes_authoritative_chain_id(
    monkeypatch, chain_id, asset, network_name
):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=True),
    )

    config = gas_networks._network_config(asset, chain_id)

    assert config is not None
    assert config["chain_id"] == chain_id
    assert config["network"] == network_name
    assert config["asset"] == asset
    assert config["rpc_url"].startswith("https://")
    assert all(url.startswith("https://") for url in config.get("rpc_fallback_urls", []))
    if chain_id in {8453, 42161, 10, 137, 43114, 42220, 100, 5000, 59144, 534352, 34443, 81457, 146, 324}:
        assert config.get("rpc_fallback_urls")
    if chain_id == 137:
        assert config["poa"] is True


@pytest.mark.parametrize(("chain_id", "asset", "network_name"), EXTRA_EVM_NETWORKS)
def test_extra_evm_network_rejects_wrong_asset(monkeypatch, chain_id, asset, network_name):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=True),
    )

    wrong_asset = "BNB" if asset != "BNB" else "ETH"
    assert gas_networks._network_config(wrong_asset, chain_id) is None
