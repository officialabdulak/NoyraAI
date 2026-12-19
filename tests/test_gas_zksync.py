import asyncio
import os
from decimal import Decimal
from types import SimpleNamespace

import pytest
from eth_account import Account

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import gas_networks
from app.gas_networks import GasNetworkError, NativeTransferEstimate

DEST = "0x2222222222222222222222222222222222222222"


class FakeProvider:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def make_request(self, method, params):
        self.calls.append((method, params))
        if self.error:
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": self.error}}
        return {"jsonrpc": "2.0", "id": 1, "result": self.result}


class FakeEth:
    def __init__(self, balance=10**18, gas_price=45_250_000):
        self._balance, self.gas_price = balance, gas_price
        self.sent = []

    def get_balance(self, _):
        return self._balance

    def estimate_gas(self, _):  # must never be used for zkSync
        raise AssertionError("eth_estimateGas must not be used for zkSync Era")


def fee_result(gas_limit=0x34836, max_fee=0x2b275d0, pubdata=0xd):
    return {"gas_limit": hex(gas_limit), "max_fee_per_gas": hex(max_fee),
            "max_priority_fee_per_gas": "0x0", "gas_per_pubdata_limit": hex(pubdata)}


def make_adapter(monkeypatch, chain_id, provider, eth, account):
    network = gas_networks._network_config("ETH", chain_id)
    w3 = SimpleNamespace(provider=provider, eth=eth)

    async def fake_web3(self, asset, cid=None):
        return w3, network

    monkeypatch.setattr(gas_networks.EvmNativeGasAdapter, "_web3", fake_web3)
    monkeypatch.setattr(gas_networks, "_hot_account", lambda n=None: account)
    return gas_networks.EvmNativeGasAdapter()


@pytest.fixture
def settings(monkeypatch):
    s = SimpleNamespace(
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED=False,
        GAS_MAINNET_BROADCAST_ENABLED=True,
        GAS_MULTICHAIN_MAINNET_ENABLED=True,
    )
    monkeypatch.setattr(gas_networks, "get_settings", lambda: s)
    return s


def test_zksync_registry_chain_ids_and_separate_wallets(settings):
    main = gas_networks._network_config("ETH", 324)
    test = gas_networks._network_config("ETH", 312)
    assert main["wallet_key_id"] == "zksync:mainnet" and main["fee_model"] == "zksync"
    assert test["wallet_key_id"] == "zksync:testnet" and test["fee_model"] == "zksync"
    assert test["network"] == "zkSync Era Testnet"
    assert 300 not in gas_networks._EVM_TESTNET_NETWORKS  # legacy Sepolia ID is not served


def test_zksync_testnet_quote_uses_isolated_test_ledger():
    from app.gas import GasService
    assert GasService._is_testnet_quote({"asset": "ETH", "chain_id": 312})
    assert not GasService._is_testnet_quote({"asset": "ETH", "chain_id": 324})


def test_zksync_estimate_uses_zks_estimateFee_with_pubdata_buffer(monkeypatch, settings):
    account = Account.create()
    provider, eth = FakeProvider(fee_result()), FakeEth()
    adapter = make_adapter(monkeypatch, 312, provider, eth, account)
    est = asyncio.run(adapter.estimate_transfer("ETH", DEST, Decimal("0.001"), Decimal("3000"), chain_id=312))
    assert provider.calls[0][0] == "zks_estimateFee"
    assert provider.calls[0][1][0]["from"] == account.address
    assert est.gas_limit == int(0x34836 * 1.2)
    assert est.max_fee_per_gas == int(0x2b275d0 * 1.2)  # estimate fee above gas_price
    assert est.gas_per_pubdata == 13
    assert est.chain_id == 312
    assert est.network_fee_native == Decimal(est.gas_limit * est.max_fee_per_gas) / Decimal(10**18)


def test_zksync_estimate_rejects_pubdata_above_default_limit(monkeypatch, settings):
    adapter = make_adapter(monkeypatch, 312, FakeProvider(fee_result(pubdata=60_000)), FakeEth(), Account.create())
    with pytest.raises(GasNetworkError, match="pubdata"):
        asyncio.run(adapter.estimate_transfer("ETH", DEST, Decimal("0.001"), Decimal("3000"), chain_id=312))


def test_zksync_estimate_surfaces_rpc_error(monkeypatch, settings):
    adapter = make_adapter(monkeypatch, 312, FakeProvider(error="insufficient funds"), FakeEth(), Account.create())
    with pytest.raises(GasNetworkError, match="fee estimation failed"):
        asyncio.run(adapter.estimate_transfer("ETH", DEST, Decimal("0.001"), Decimal("3000"), chain_id=312))


def test_zksync_estimate_checks_treasury_balance_for_amount_plus_fee(monkeypatch, settings):
    adapter = make_adapter(monkeypatch, 312, FakeProvider(fee_result()), FakeEth(balance=10**15), Account.create())
    with pytest.raises(GasNetworkError, match="does not have enough funds"):
        asyncio.run(adapter.estimate_transfer("ETH", DEST, Decimal("0.001"), Decimal("3000"), chain_id=312))


def test_zksync_mainnet_estimate_locked_by_own_flag_not_global(monkeypatch, settings):
    settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    # global flags unlocked, zkSync flag locked -> still locked
    adapter = gas_networks.EvmNativeGasAdapter()
    with pytest.raises(GasNetworkError, match="zkSync Era Mainnet transfers are locked"):
        asyncio.run(adapter._web3("ETH", 324))


def test_zksync_lock_defaults_false_and_is_independent():
    from app.config import Settings
    assert Settings.model_fields["GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED"].default is False
    net = gas_networks._EXTRA_EVM_NETWORKS[324]
    assert net["mainnet_lock_setting"] == "GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED"
    # Other networks are not affected by the zkSync lock.
    assert not any(
        n.get("mainnet_lock_setting") for cid, n in gas_networks._EXTRA_EVM_NETWORKS.items() if cid != 324
    )


def test_zksync_mainnet_broadcast_lock(settings):
    net = gas_networks._EXTRA_EVM_NETWORKS[324]
    with pytest.raises(GasNetworkError, match="locked"):
        gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=net)
    settings.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = True
    gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=net)
    # Global flag unlocked does not unlock zkSync when its own flag is off.
    settings.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = False
    settings.GAS_MAINNET_BROADCAST_ENABLED = True
    with pytest.raises(GasNetworkError):
        gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=net)
    # Testnet is never blocked; the zkSync flag also does not unlock other chains.
    gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=True, network=net)
    settings.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = True
    settings.GAS_MAINNET_BROADCAST_ENABLED = False
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are locked"):
        gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=gas_networks._EXTRA_EVM_NETWORKS[8453])


def _estimate(account, **kw):
    base = dict(asset="ETH", network="zkSync Era Testnet", chain_id=312,
                explorer_url="x", wallet_address=account.address, destination_address=DEST,
                gas_limit=int(0x34836 * 1.2), max_fee_per_gas=int(0x2b275d0 * 1.2),
                network_fee_native=Decimal("0.001"), network_fee_usd=Decimal("3"), gas_per_pubdata=13)
    base.update(kw)
    return NativeTransferEstimate(**base)


def test_zksync_broadcast_refuses_when_fee_rose_above_quote_before_persisting(monkeypatch, settings):
    account = Account.create()
    provider = FakeProvider(fee_result(gas_limit=0x34836 * 2))
    adapter = make_adapter(monkeypatch, 312, provider, FakeEth(), account)
    persisted = []

    async def persist(h, raw):
        persisted.append(h)

    with pytest.raises(GasNetworkError, match="rose above the saved quote"):
        asyncio.run(adapter.broadcast_transfer("ETH", DEST, Decimal("0.001"), _estimate(account), persist_before_broadcast=persist))
    assert persisted == []


def test_zksync_broadcast_rechecks_balance_then_persists_signed_tx_before_send(monkeypatch, settings):
    account = Account.create()
    provider = FakeProvider(fee_result())
    eth = FakeEth(balance=10**18)
    eth.get_transaction_count = lambda *_: 7
    order = []

    def send(raw):
        order.append("send")
        raise RuntimeError("boom")

    eth.send_raw_transaction = send
    eth.get_transaction = lambda h: (_ for _ in ()).throw(RuntimeError("unknown"))
    adapter = make_adapter(monkeypatch, 312, provider, eth, account)
    monkeypatch.setattr(adapter, "decrypt_saved_transaction", lambda x: x, raising=False)
    monkeypatch.setattr(gas_networks, "_fernet", lambda: SimpleNamespace(encrypt=lambda b: b"enc"))

    async def persist(h, raw):
        order.append("persist")

    with pytest.raises(GasNetworkError, match="uncertain"):
        asyncio.run(adapter.broadcast_transfer("ETH", DEST, Decimal("0.001"), _estimate(account), persist_before_broadcast=persist))
    assert order == ["persist", "send"]  # uncertain result keeps reservation, never refunds

    # Treasury underfunded for amount + fee -> nothing is persisted.
    order.clear()
    eth._balance = 10**15
    with pytest.raises(GasNetworkError, match="no longer covers"):
        asyncio.run(adapter.broadcast_transfer("ETH", DEST, Decimal("0.001"), _estimate(account), persist_before_broadcast=persist))
    assert order == []


def test_zksync_mainnet_broadcast_blocked_before_any_rpc(monkeypatch, settings):
    settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    account = Account.create()
    adapter = gas_networks.EvmNativeGasAdapter()
    est = _estimate(account, chain_id=324, network="zkSync Era")
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are locked"):
        asyncio.run(adapter.broadcast_transfer("ETH", DEST, Decimal("0.001"), est, persist_before_broadcast=lambda *a: None))
