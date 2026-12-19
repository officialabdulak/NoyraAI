import os
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import bot

UNFINISHED = ["SUI", "APTOS", "INJ", "ADA", "DOT", "ATOM"]


def test_unfinished_native_networks_stay_coming_soon():
    for key in UNFINISHED:
        assert bot._NATIVE_GAS_NETWORK_CATALOG[key]["enabled"] is False, key
    # zkSync is listed for discovery, but both encrypted readiness pairs start locked.
    from app import gas_readiness
    state = gas_readiness.cached_state()
    assert bot._NATIVE_GAS_NETWORK_CATALOG["ZKSYNC"]["enabled"] is True
    assert not gas_readiness.is_unlocked(state, "zksync", "mainnet")
    assert not gas_readiness.is_unlocked(state, "zksync", "testnet")


def test_sonic_is_distinct_from_fantom_opera():
    assert "FANTOM" not in bot._NATIVE_GAS_NETWORK_CATALOG
    assert bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]["chain_id"] == 146
    assert bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]["chain_id"] != 250
