import os

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import bot, gas_networks


def test_sonic_146_is_the_live_s_network_and_fantom_opera_is_not_a_rollout_target():
    sonic = bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]
    assert sonic["asset"] == "S" and sonic["chain_id"] == 146 and sonic["enabled"] is True
    assert "FANTOM" not in bot._NATIVE_GAS_NETWORK_CATALOG
    assert not any(n["name"] == "Fantom Opera" or n["asset"] == "FTM" for n in bot._NATIVE_GAS_NETWORK_CATALOG.values())


def test_fantom_search_terms_do_not_resolve_to_sonic():
    for term in ("fantom", "fantom opera", "opera", "ftm", "250"):
        assert "SONIC" not in bot._find_native_asset_matches(term), term
    assert bot._find_native_asset_matches("sonic") == ["SONIC"]


def test_chain_250_is_not_in_any_transfer_registry_and_sonic_is_not_remapped():
    assert 250 not in gas_networks._EXTRA_EVM_NETWORKS
    assert 250 not in gas_networks._EVM_TESTNET_NETWORKS
    assert 4002 not in gas_networks._EVM_TESTNET_NETWORKS
    assert gas_networks._network_config("FTM", 250) is None
    assert "FTM" not in gas_networks.supported_evm_assets()
    assert gas_networks._EXTRA_EVM_NETWORKS[146]["asset"] == "S"
    assert gas_networks._EXTRA_EVM_NETWORKS[146]["network"] == "Sonic"
    # No Opera RPC is silently reused for Sonic, and vice versa.
    sonic_urls = {gas_networks._EXTRA_EVM_NETWORKS[146]["rpc_url"], *gas_networks._EXTRA_EVM_NETWORKS[146]["rpc_fallback_urls"]}
    assert not any("fantom" in u or "ftm" in u for u in sonic_urls)
    assert gas_networks._network_config("S", 250) is None
    assert gas_networks._network_config("FTM", 146) is None
