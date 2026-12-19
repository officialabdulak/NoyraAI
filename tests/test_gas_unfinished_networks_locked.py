import os
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import bot

UNFINISHED = ["ZKSYNC", "SUI", "APTOS", "NEAR", "INJ", "ADA", "DOT", "ATOM"]


def test_unfinished_native_networks_stay_coming_soon():
    for key in UNFINISHED:
        assert bot._NATIVE_GAS_NETWORK_CATALOG[key]["enabled"] is False, key


def test_sonic_is_distinct_from_fantom_opera():
    assert "FANTOM" not in bot._NATIVE_GAS_NETWORK_CATALOG
    assert bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]["chain_id"] == 146
    assert bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]["chain_id"] != 250
