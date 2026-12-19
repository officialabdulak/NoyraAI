import pytest

from app.gas_non_evm import non_evm_network_config


@pytest.mark.parametrize("network", ["tron", "sui", "aptos", "near"])
def test_non_evm_testnet_registry_is_explicit(network):
    config = non_evm_network_config(network, "testnet")
    assert config["network_id"] == network
    assert config["environment"] == "testnet"
    assert config["rpc_url"].startswith("https://")
    assert "testnet" in config["explorer"].lower() or network == "tron"


@pytest.mark.parametrize("network", ["tron", "sui", "aptos", "near"])
def test_non_evm_mainnet_registry_is_separate(network):
    mainnet = non_evm_network_config(network, "mainnet")
    testnet = non_evm_network_config(network, "testnet")
    assert mainnet["rpc_url"] != testnet["rpc_url"]
    assert mainnet["environment"] == "mainnet"
    assert testnet["environment"] == "testnet"


def test_non_evm_registry_rejects_unknown_environment():
    with pytest.raises(ValueError):
        non_evm_network_config("sui", "devnet")
