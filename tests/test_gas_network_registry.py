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
    (204, "BNB", "opBNB"),
    (25, "CRO", "Cronos"),
    (80094, "BERA", "Berachain"),
    (143, "MON", "Monad"),
    (999, "HYPE", "HyperEVM"),
    (1329, "SEI", "Sei"),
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


TESTNET_EVM_NETWORKS = [
    (5611, "BNB", "opBNB Testnet", "opbnb:testnet"),
    (338, "CRO", "Cronos Testnet", "cronos:testnet"),
    (80069, "BERA", "Berachain Bepolia", "berachain:testnet"),
    (10143, "MON", "Monad Testnet", "monad:testnet"),
    (998, "HYPE", "HyperEVM Testnet", "hyperevm:testnet"),
    (1328, "SEI", "Sei Testnet", "sei:testnet"),
]


@pytest.mark.parametrize(("chain_id", "asset", "network_name", "wallet_key_id"), TESTNET_EVM_NETWORKS)
def test_new_evm_testnet_configs_are_explicit_and_use_separate_wallet_ids(
    monkeypatch, chain_id, asset, network_name, wallet_key_id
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
    assert config["wallet_key_id"] == wallet_key_id
    assert config["rpc_url"].startswith("https://")


@pytest.mark.parametrize(("chain_id", "asset", "network_name", "wallet_key_id"), [
    (204, "BNB", "opBNB", "opbnb:mainnet"),
    (25, "CRO", "Cronos", "cronos:mainnet"),
    (80094, "BERA", "Berachain", "berachain:mainnet"),
    (143, "MON", "Monad", "monad:mainnet"),
    (999, "HYPE", "HyperEVM", "hyperevm:mainnet"),
    (1329, "SEI", "Sei", "sei:mainnet"),
])
def test_new_evm_mainnet_configs_use_independent_wallet_ids(
    monkeypatch, chain_id, asset, network_name, wallet_key_id
):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_NATIVE_PURCHASES_TESTNET_ONLY=False),
    )
    config = gas_networks._network_config(asset, chain_id)
    assert config is not None
    assert config["chain_id"] == chain_id
    assert config["network"] == network_name
    assert config["wallet_key_id"] == wallet_key_id


def test_hot_account_uses_network_environment_wallet(monkeypatch):
    from eth_account import Account

    mainnet = Account.create()
    testnet = Account.create()
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(
            GAS_MULTICHAIN_WALLETS_JSON=(
                f'{{"opbnb:mainnet":"{mainnet.key.hex()}","opbnb:testnet":"{testnet.key.hex()}"}}'
            ),
            GAS_WALLET_PRIVATE_KEY="",
        ),
    )
    mainnet_account = gas_networks._hot_account({"wallet_key_id": "opbnb:mainnet"})
    testnet_account = gas_networks._hot_account({"wallet_key_id": "opbnb:testnet"})
    assert mainnet_account.address == mainnet.address
    assert testnet_account.address == testnet.address
    assert mainnet_account.address != testnet_account.address


def test_new_multichain_mainnet_is_locked_by_default(monkeypatch):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_MULTICHAIN_MAINNET_ENABLED=False),
    )
    with pytest.raises(gas_networks.GasNetworkError, match="Mainnet transfers are locked"):
        gas_networks._ensure_multichain_mainnet_enabled({"wallet_key_id": "sei:mainnet"})


def test_new_multichain_testnet_wallet_is_not_blocked(monkeypatch):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_MULTICHAIN_MAINNET_ENABLED=False),
    )
    gas_networks._ensure_multichain_mainnet_enabled({"wallet_key_id": "sei:testnet"})


def test_new_multichain_mainnet_can_only_unlock_with_explicit_setting(monkeypatch):
    monkeypatch.setattr(
        gas_networks,
        "get_settings",
        lambda: SimpleNamespace(GAS_MULTICHAIN_MAINNET_ENABLED=True),
    )
    gas_networks._ensure_multichain_mainnet_enabled({"wallet_key_id": "sei:mainnet"})
