import os
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import bot

UNFINISHED = ["ZKSYNC", "FANTOM", "SUI", "APTOS", "NEAR", "INJ", "ADA", "DOT", "ATOM"]


def test_unfinished_native_networks_stay_coming_soon():
    for key in UNFINISHED:
        assert bot._NATIVE_GAS_NETWORK_CATALOG[key]["enabled"] is False, key


def test_fantom_is_not_sonic():
    assert bot._NATIVE_GAS_NETWORK_CATALOG["FANTOM"]["name"] == "Fantom Opera"
    assert bot._NATIVE_GAS_NETWORK_CATALOG["SONIC"]["chain_id"] == 146
