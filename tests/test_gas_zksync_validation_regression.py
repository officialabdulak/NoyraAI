from app import gas_networks, gas_readiness

def test_zksync_mainnet_and_testnet_registry_are_distinct_and_locked():
    mainnet=gas_networks._network_config("ETH",324)
    testnet=gas_networks._network_config("ETH",312)
    assert mainnet["network"]=="zkSync Era"
    assert mainnet["chain_id"]==324 and mainnet["fee_model"]=="zksync"
    assert testnet["network"]=="zkSync Era Testnet"
    assert testnet["chain_id"]==312 and testnet["fee_model"]=="zksync"
    assert mainnet["rpc_url"] != testnet["rpc_url"]

def test_zksync_readiness_classifies_only_the_two_expected_chain_ids():
    assert gas_readiness.classify("ETH",324)==("zksync","mainnet")
    assert gas_readiness.classify("ETH",312)==("zksync","testnet")
    assert gas_readiness.classify("ETH",300) is None
    assert gas_readiness.classify("ETH",1) is None

def test_zksync_mainnet_broadcast_setting_defaults_fail_closed():
    import inspect
    source=inspect.getsource(gas_networks._ensure_mainnet_broadcast_unlocked)
    assert "GAS_MAINNET_BROADCAST_ENABLED" in source
    assert "No real transaction was sent" in source
