import os

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import bot, gas_networks


def test_fantom_opera_stays_coming_soon_and_is_not_sonic():
    fantom = bot._NATIVE_GAS_NETWORK_CATALOG["FANTOM"]
    sonic = bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]
    assert fantom["enabled"] is False
    assert fantom["asset"] == "FTM" and sonic["asset"] == "S"
    assert sonic["chain_id"] == 146
    assert fantom.get("chain_id") in (None, 250)  # never 146


def test_fantom_opera_chain_250_is_not_in_any_transfer_registry():
    # Opera (250) halted at block 124466411 when checked on 2026-12-19; no
    # registry entry means the adapter cannot resolve or broadcast to it.
    assert 250 not in gas_networks._EXTRA_EVM_NETWORKS
    assert 250 not in gas_networks._EVM_TESTNET_NETWORKS
    assert 4002 not in gas_networks._EVM_TESTNET_NETWORKS
    assert gas_networks._network_config("FTM", 250) is None
    assert "FTM" not in gas_networks.supported_evm_assets()


def test_sonic_registry_is_not_reused_for_opera():
    assert gas_networks._EXTRA_EVM_NETWORKS[146]["asset"] == "S"
    assert gas_networks._network_config("FTM", 146) is None
    assert gas_networks._network_config("S", 250) is None
