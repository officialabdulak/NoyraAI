import asyncio
import json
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


class FakeEth:
    """Fake web3.eth exposing only the supported Era methods (no zks_estimateFee)."""

    def __init__(self, balance=10**18, gas_price=45_250_000, gas=0x2b75f):
        self._balance, self.gas_price, self._gas = balance, gas_price, gas
        self.estimate_calls = []
        self.sent = []

    def get_balance(self, _):
        return self._balance

    def estimate_gas(self, call):
        self.estimate_calls.append(call)
        if isinstance(self._gas, Exception):
            raise self._gas
        return self._gas


def make_adapter(monkeypatch, chain_id, eth, account):
    network = gas_networks._network_config("ETH", chain_id)
    w3 = SimpleNamespace(provider=None, eth=eth)

    async def fake_web3(self, asset, cid=None, *, readiness_check=False):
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
    # The Super Admin readiness gate (Neon-backed) has its own tests in
    # test_gas_readiness.py; these tests cover the zkSync adapter's chain semantics.
    async def allow(*_args, **_kwargs):
        return None

    monkeypatch.setattr(gas_networks, "_readiness_stage", allow)
    monkeypatch.setattr(gas_networks, "_readiness_reserve", allow)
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


def quote(adapter, chain_id=312):
    return asyncio.run(adapter.estimate_transfer("ETH", DEST, Decimal("0.001"), Decimal("3000"), chain_id=chain_id))


def test_zksync_estimate_uses_supported_methods_with_buffer(monkeypatch, settings):
    account = Account.create()
    eth = FakeEth()
    est = quote(make_adapter(monkeypatch, 312, eth, account))
    assert eth.estimate_calls[0]["from"] == account.address and eth.estimate_calls[0]["chainId"] == 312
    assert est.gas_limit == int(0x2b75f * 1.2)
    assert est.max_fee_per_gas == int(45_250_000 * 1.2)
    assert est.chain_id == 312
    # Quote fee equals exactly what will be signed: gas_limit * max_fee_per_gas.
    assert est.network_fee_native == Decimal(est.gas_limit * est.max_fee_per_gas) / Decimal(10**18)


def test_zksync_never_calls_deprecated_zks_estimateFee():
    import inspect
    src = inspect.getsource(gas_networks)
    assert '"zks_estimateFee"' not in src and "'zks_estimateFee'" not in src


@pytest.mark.parametrize("bad", [0, -5, None, "nonsense", 1.5, 10, 10**9, True])
def test_zksync_estimate_rejects_malformed_gas_estimate(monkeypatch, settings, bad):
    adapter = make_adapter(monkeypatch, 312, FakeEth(gas=bad), Account.create())
    with pytest.raises(GasNetworkError, match="zkSync fee estimat"):
        quote(adapter)


@pytest.mark.parametrize("bad_price", [0, -1, None, "x"])
def test_zksync_estimate_rejects_malformed_gas_price(monkeypatch, settings, bad_price):
    adapter = make_adapter(monkeypatch, 312, FakeEth(gas_price=bad_price), Account.create())
    with pytest.raises(GasNetworkError, match="zkSync fee estimat"):
        quote(adapter)


def test_zksync_estimate_surfaces_rpc_failure_and_unsupported_method(monkeypatch, settings):
    for exc in (RuntimeError("insufficient funds for gas + value"), ValueError({"code": -32601, "message": "method not found"})):
        adapter = make_adapter(monkeypatch, 312, FakeEth(gas=exc), Account.create())
        with pytest.raises(GasNetworkError, match="fee estimation failed"):
            quote(adapter)


def test_zksync_estimate_checks_treasury_balance_for_amount_plus_fee(monkeypatch, settings):
    adapter = make_adapter(monkeypatch, 312, FakeEth(balance=10**15), Account.create())
    with pytest.raises(GasNetworkError, match="does not have enough funds"):
        quote(adapter)


def test_zksync_wrong_chain_id_rpc_is_rejected(monkeypatch, settings):
    """The real _web3 rejects an endpoint whose eth_chainId is not the registry chain ID."""
    class FakeWeb3:
        HTTPProvider = staticmethod(lambda *a, **k: None)

        def __init__(self, *a, **k):
            self.eth = SimpleNamespace(chain_id=1, get_block=lambda *_: {})

        def is_connected(self):
            return True

    monkeypatch.setattr(gas_networks, "Web3", FakeWeb3)
    with pytest.raises(GasNetworkError, match="wrong chain ID 1; expected 312"):
        asyncio.run(gas_networks.EvmNativeGasAdapter()._web3("ETH", 312))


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
                gas_limit=int(0x2b75f * 1.2), max_fee_per_gas=int(45_250_000 * 1.2),
                network_fee_native=Decimal(int(0x2b75f * 1.2) * int(45_250_000 * 1.2)) / Decimal(10**18), network_fee_usd=Decimal("3"))
    base.update(kw)
    return NativeTransferEstimate(**base)


class Recorder:
    def __init__(self):
        self.persisted, self.order = [], []

    async def persist(self, h, raw):
        self.order.append("persist")
        self.persisted.append((h, raw))


def _broadcast(adapter, account, rec, **kw):
    return asyncio.run(adapter.broadcast_transfer(
        "ETH", DEST, Decimal("0.001"), _estimate(account, **kw), persist_before_broadcast=rec.persist))


@pytest.mark.parametrize("kw", [dict(gas=0x2b75f * 2), dict(gas_price=int(45_250_000 * 1.5))])
def test_zksync_broadcast_refuses_when_fee_rose_above_quote_before_persisting(monkeypatch, settings, kw):
    account, rec = Account.create(), Recorder()
    adapter = make_adapter(monkeypatch, 312, FakeEth(**kw), account)
    with pytest.raises(GasNetworkError, match="rose above the saved quote"):
        _broadcast(adapter, account, rec)
    assert rec.persisted == []


def test_zksync_broadcast_refuses_quote_whose_fee_ceiling_is_understated(monkeypatch, settings):
    account, rec = Account.create(), Recorder()
    adapter = make_adapter(monkeypatch, 312, FakeEth(), account)
    with pytest.raises(GasNetworkError, match="fee ceiling"):
        _broadcast(adapter, account, rec, network_fee_native=Decimal("0.0000001"))
    assert rec.persisted == []


def _eth_for_broadcast(order, balance=10**18):
    eth = FakeEth(balance=balance)
    eth.get_transaction_count = lambda *_: 7

    def send(raw):
        order.append("send")
        raise RuntimeError("boom")

    eth.send_raw_transaction = send
    eth.get_transaction = lambda h: (_ for _ in ()).throw(RuntimeError("unknown"))
    return eth


def test_zksync_broadcast_rechecks_balance_then_persists_signed_tx_before_send(monkeypatch, settings):
    account, rec = Account.create(), Recorder()
    eth = _eth_for_broadcast(rec.order)
    adapter = make_adapter(monkeypatch, 312, eth, account)
    monkeypatch.setattr(gas_networks, "_fernet", lambda: SimpleNamespace(encrypt=lambda b: b"enc"))
    with pytest.raises(GasNetworkError, match="uncertain"):
        _broadcast(adapter, account, rec)
    assert rec.order == ["persist", "send"]  # uncertain result keeps reservation, never refunds
    assert len(rec.persisted) == 1 and rec.persisted[0][0].startswith("0x")

    # Treasury underfunded for amount + fee at signing time -> nothing is persisted.
    rec.order.clear(); rec.persisted.clear()
    eth._balance = 10**15
    with pytest.raises(GasNetworkError, match="no longer covers"):
        _broadcast(adapter, account, rec)
    assert rec.order == []


def test_zksync_signed_tx_is_legacy_chain_bound_and_within_quote_ceiling(monkeypatch, settings):
    from eth_account import Account as A
    account, rec = Account.create(), Recorder()
    eth = _eth_for_broadcast(rec.order)
    adapter = make_adapter(monkeypatch, 312, eth, account)
    monkeypatch.setattr(gas_networks, "_fernet", lambda: SimpleNamespace(encrypt=lambda b: b"enc"))
    seen = {}
    real_sign = type(account).sign_transaction

    def spy(self, tx):
        seen.update(tx)
        return real_sign(self, tx)

    monkeypatch.setattr(type(account), "sign_transaction", spy, raising=False)
    with pytest.raises(GasNetworkError):
        _broadcast(adapter, account, rec)
    est = _estimate(account)
    assert seen["chainId"] == 312 and seen["gas"] == est.gas_limit and seen["gasPrice"] == est.max_fee_per_gas
    assert "maxFeePerGas" not in seen  # legacy type 0, explicit gasPrice ceiling
    assert Decimal(seen["gas"] * seen["gasPrice"]) / Decimal(10**18) <= est.network_fee_native


class FullEth(FakeEth):
    """Eth fake that confirms the signed transaction for receipt/reconciliation paths."""

    def __init__(self, *, receipt=None, tx_value=10**15, tx_to=DEST, **kw):
        super().__init__(**kw)
        self.receipt, self.tx_value, self.tx_to = receipt, tx_value, tx_to
        self.sent_raw = []
        self.get_transaction_count = lambda *_: 7

    def send_raw_transaction(self, raw):
        self.sent_raw.append(raw)
        return gas_networks.Web3.keccak(raw)

    def wait_for_transaction_receipt(self, h, timeout):
        return self.receipt(h)

    def get_transaction(self, h):
        return {"to": self.tx_to, "value": self.tx_value, "chainId": 312}


def _receipt(status=1, price=45_250_000, gas_used=0x2b75f, hash_override=None):
    return lambda h: {"status": status, "gasUsed": gas_used, "effectiveGasPrice": price,
                      "transactionHash": bytes.fromhex((hash_override or h)[2:])}


def test_zksync_receipt_success_and_validation(monkeypatch, settings):
    account, rec = Account.create(), Recorder()
    monkeypatch.setattr(gas_networks, "_fernet", lambda: SimpleNamespace(encrypt=lambda b: b"enc"))
    eth = FullEth(receipt=_receipt())
    result = _broadcast(make_adapter(monkeypatch, 312, eth, account), account, rec)
    assert result.tx_hash == rec.persisted[0][0] and rec.order == ["persist"]
    assert result.network_fee_native == Decimal(0x2b75f * 45_250_000) / Decimal(10**18)

    # Receipt for a different transaction hash -> manual review, not success.
    eth = FullEth(receipt=_receipt(hash_override="0x" + "11" * 32))
    with pytest.raises(GasNetworkError, match="different transaction") as ei:
        _broadcast(make_adapter(monkeypatch, 312, eth, account), account, Recorder())
    assert ei.value.manual_review

    # Effective price above the quote ceiling -> manual review.
    eth = FullEth(receipt=_receipt(price=int(45_250_000 * 1.2) + 1))
    with pytest.raises(GasNetworkError, match="quote-bound ceiling") as ei:
        _broadcast(make_adapter(monkeypatch, 312, eth, account), account, Recorder())
    assert ei.value.manual_review

    # Reverted on-chain -> definitive failure carrying the actual fee.
    eth = FullEth(receipt=_receipt(status=0))
    with pytest.raises(GasNetworkError, match="failed on-chain") as ei:
        _broadcast(make_adapter(monkeypatch, 312, eth, account), account, Recorder())
    assert ei.value.definitive_failure

    # Confirmed transaction with the wrong value -> manual review.
    eth = FullEth(receipt=_receipt(), tx_value=1)
    with pytest.raises(GasNetworkError, match="does not match") as ei:
        _broadcast(make_adapter(monkeypatch, 312, eth, account), account, Recorder())
    assert ei.value.manual_review


def test_zksync_reconcile_pending_rebroadcasts_same_signed_tx_and_confirms(monkeypatch, settings):
    from web3.exceptions import TransactionNotFound
    account, rec = Account.create(), Recorder()
    raw = b"\x01\x02signed"
    h = gas_networks.Web3.to_hex(gas_networks.Web3.keccak(raw))
    eth = FullEth(receipt=_receipt())
    state = {"mined": False}

    def get_receipt(x):
        if not state["mined"]:
            raise TransactionNotFound(x)
        return _receipt()(x)

    def get_tx(x):
        if not state["mined"] and not eth.sent_raw:
            raise TransactionNotFound(x)
        return {"to": DEST, "value": 10**15, "chainId": 312}

    eth.get_transaction_receipt, eth.get_transaction = get_receipt, get_tx
    adapter = make_adapter(monkeypatch, 312, eth, account)
    monkeypatch.setattr(adapter, "decrypt_saved_transaction", lambda x: raw)
    est = _estimate(account)
    args = ("ETH", DEST, Decimal("0.001"), h, "enc", est)
    # Not visible -> the exact persisted bytes are rebroadcast (idempotent), still pending.
    assert asyncio.run(adapter.reconcile_saved_transfer(*args)) is None
    assert eth.sent_raw == [raw]
    # Mined -> reconciled with validated receipt.
    state["mined"] = True
    result = asyncio.run(adapter.reconcile_saved_transfer(*args))
    assert result.tx_hash == h
    # Receipt hash mismatch is surfaced for manual review.
    eth.get_transaction_receipt = lambda x: _receipt(hash_override="0x" + "22" * 32)(x)
    with pytest.raises(GasNetworkError, match="different transaction"):
        asyncio.run(adapter.reconcile_saved_transfer(*args))


def test_zksync_mainnet_broadcast_blocked_before_any_rpc(monkeypatch, settings):
    settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    account = Account.create()
    adapter = gas_networks.EvmNativeGasAdapter()
    est = _estimate(account, chain_id=324, network="zkSync Era")
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are locked"):
        asyncio.run(adapter.broadcast_transfer("ETH", DEST, Decimal("0.001"), est, persist_before_broadcast=lambda *a: None))


# ---- Super Admin Mainnet toggle readiness guard ----------------------------

KEY_ACCOUNT = Account.create()
TESTNET_TX = "0x" + "ab" * 32
TEST_ACCOUNT = Account.create()
GOOD_RECEIPT = {"status": 1, "transactionHash": bytes.fromhex("ab" * 32), "from": TEST_ACCOUNT.address}


@pytest.fixture
def ready(monkeypatch):
    from cryptography.fernet import Fernet
    s = SimpleNamespace(
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=False,
        GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED=False,
        GAS_MAINNET_BROADCAST_ENABLED=False,
        GAS_MULTICHAIN_MAINNET_ENABLED=False,
        WALLET_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        GAS_MULTICHAIN_WALLETS_JSON=json.dumps({"zksync:mainnet": KEY_ACCOUNT.key.hex(), "zksync:testnet": TEST_ACCOUNT.key.hex()}),
        GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS=KEY_ACCOUNT.address,
        GAS_ZKSYNC_MIN_RESERVE_ETH="0.01",
        GAS_ZKSYNC_REPRESENTATIVE_TRANSFER_ETH="0.01",
        GAS_ZKSYNC_TESTNET_VALIDATION_TX=TESTNET_TX,
    )
    monkeypatch.setattr(gas_networks, "get_settings", lambda: s)
    return s


def readiness_adapter(monkeypatch, main_eth=None, test_receipt=None, wrong_chain=False, calls=None):
    main_eth = main_eth or FakeEth()
    test_eth = SimpleNamespace(get_transaction_receipt=lambda h: (test_receipt if test_receipt is not None else GOOD_RECEIPT))

    async def fake_web3(self, asset, cid=None, *, readiness_check=False):
        if calls is not None:
            calls.append((cid, readiness_check))
        if wrong_chain and cid == 324:
            raise GasNetworkError("Could not connect to a working zkSync Era RPC endpoint. wrong chain ID 1; expected 324")
        return SimpleNamespace(eth=test_eth if cid == 312 else main_eth), gas_networks._network_config("ETH", cid)

    monkeypatch.setattr(gas_networks.EvmNativeGasAdapter, "_web3", fake_web3)
    return gas_networks.EvmNativeGasAdapter()


def verify(adapter):
    return asyncio.run(gas_networks.verify_zksync_mainnet_readiness(adapter))


def test_toggle_guard_passes_only_when_everything_is_verified_and_sends_nothing(monkeypatch, ready):
    calls = []
    main_eth = FakeEth(balance=10**18)
    main_eth.send_raw_transaction = lambda raw: (_ for _ in ()).throw(AssertionError("no tx during toggle"))
    out = verify(readiness_adapter(monkeypatch, main_eth, calls=calls))
    assert out["address"] == KEY_ACCOUNT.address and out["chain_id"] == 324
    assert out["required_wei"] == 10**16 + 10**16 + out["fee_wei"]
    assert all(flag for _, flag in calls)  # read-only probes bypass the lock but never flip it
    assert ready.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED is False
    assert main_eth.estimate_calls[0]["from"] == KEY_ACCOUNT.address  # fresh fee estimate


def test_toggle_guard_defaults_are_fail_closed():
    from app.config import Settings
    f = Settings.model_fields
    assert f["GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED"].default is False
    assert f["GAS_ZKSYNC_MIN_RESERVE_ETH"].default == "0"
    assert f["GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS"].default == ""
    assert f["GAS_ZKSYNC_TESTNET_VALIDATION_TX"].default == ""


def test_toggle_guard_refuses_testnet_mode(monkeypatch, ready):
    ready.GAS_NATIVE_PURCHASES_TESTNET_ONLY = True
    with pytest.raises(GasNetworkError, match="Mainnet mode"):
        verify(readiness_adapter(monkeypatch))


def test_toggle_guard_never_passes_on_truthy_wallet_string(monkeypatch, ready):
    ready.GAS_MULTICHAIN_WALLETS_JSON = json.dumps({"zksync:mainnet": "not-a-key"})
    with pytest.raises(GasNetworkError, match="invalid"):
        verify(readiness_adapter(monkeypatch))
    ready.GAS_MULTICHAIN_WALLETS_JSON = json.dumps({})
    with pytest.raises(GasNetworkError, match="not configured"):
        verify(readiness_adapter(monkeypatch))
    ready.GAS_MULTICHAIN_WALLETS_JSON = "{not json"
    with pytest.raises(GasNetworkError, match="invalid"):
        verify(readiness_adapter(monkeypatch))


def test_toggle_guard_wallet_must_match_expected_address(monkeypatch, ready):
    ready.GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS = Account.create().address
    with pytest.raises(GasNetworkError, match="does not match the expected address"):
        verify(readiness_adapter(monkeypatch))
    ready.GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS = ""
    with pytest.raises(GasNetworkError, match="EXPECTED_ADDRESS"):
        verify(readiness_adapter(monkeypatch))


def test_toggle_guard_requires_usable_encryption_config(monkeypatch, ready):
    for bad in ("", "short"):
        ready.WALLET_ENCRYPTION_KEY = bad
        with pytest.raises(GasNetworkError, match="encryption"):
            verify(readiness_adapter(monkeypatch))


def test_toggle_guard_requires_reserve_config(monkeypatch, ready):
    for bad in ("0", "", "abc", "-1"):
        ready.GAS_ZKSYNC_MIN_RESERVE_ETH = bad
        with pytest.raises(GasNetworkError, match="MIN_RESERVE_ETH"):
            verify(readiness_adapter(monkeypatch))


def test_toggle_guard_requires_durable_successful_testnet_validation(monkeypatch, ready):
    ready.GAS_ZKSYNC_TESTNET_VALIDATION_TX = ""
    with pytest.raises(GasNetworkError, match="testnet validation"):
        verify(readiness_adapter(monkeypatch))
    ready.GAS_ZKSYNC_TESTNET_VALIDATION_TX = TESTNET_TX
    with pytest.raises(GasNetworkError, match="not a confirmed success"):
        verify(readiness_adapter(monkeypatch, test_receipt={"status": 0}))


def test_toggle_guard_rejects_wrong_chain_id_rpc(monkeypatch, ready):
    with pytest.raises(GasNetworkError, match="wrong chain ID"):
        verify(readiness_adapter(monkeypatch, wrong_chain=True))


def test_toggle_guard_rejects_rpc_fee_failure_and_malformed_fee(monkeypatch, ready):
    with pytest.raises(GasNetworkError, match="fee estimation failed"):
        verify(readiness_adapter(monkeypatch, FakeEth(gas=RuntimeError("rpc down"))))
    with pytest.raises(GasNetworkError, match="zkSync fee estimat"):
        verify(readiness_adapter(monkeypatch, FakeEth(gas="garbage")))


def test_toggle_guard_balance_must_cover_reserve_plus_transfer_plus_fee(monkeypatch, ready):
    # Covers reserve + transfer but not the fee -> refused.
    with pytest.raises(GasNetworkError, match="below the minimum reserve"):
        verify(readiness_adapter(monkeypatch, FakeEth(balance=2 * 10**16)))
    # Exactly reserve + transfer + fresh fee passes.
    fee = gas_networks._zksync_quote_limits({"gas": 0x2b75f, "gas_price": 45_250_000})
    need = 2 * 10**16 + fee[0] * fee[1]
    verify(readiness_adapter(monkeypatch, FakeEth(balance=need)))
    with pytest.raises(GasNetworkError, match="below the minimum reserve"):
        verify(readiness_adapter(monkeypatch, FakeEth(balance=need - 1)))


def test_toggle_guard_lock_is_independent_of_other_chains(ready):
    # Unlocking only the zkSync flag changes nothing for any other chain.
    ready.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = True
    for cid, net in gas_networks._EXTRA_EVM_NETWORKS.items():
        if cid == 324:
            continue
        assert "mainnet_lock_setting" not in net
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are locked"):
        gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=gas_networks._EXTRA_EVM_NETWORKS[8453])
    # And other flags do not unlock zkSync.
    ready.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = False
    ready.GAS_MAINNET_BROADCAST_ENABLED = True
    ready.GAS_MULTICHAIN_MAINNET_ENABLED = True
    with pytest.raises(GasNetworkError, match="locked"):
        gas_networks._ensure_mainnet_broadcast_unlocked(is_testnet=False, network=gas_networks._EXTRA_EVM_NETWORKS[324])


def test_toggle_handler_keeps_lock_when_guard_fails_and_flips_when_it_passes(monkeypatch):
    from app import bot
    answers, writes = [], []

    class Call:
        from_user = SimpleNamespace(id=1)
        message = SimpleNamespace()

        async def answer(self, text="", show_alert=False):
            answers.append(text)

    async def role(_):
        return "super_admin"

    async def set_setting(k, v):
        writes.append((k, v))

    async def noop(call):
        return None

    s = SimpleNamespace(GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED=False, GAS_NATIVE_PURCHASES_TESTNET_ONLY=False)
    monkeypatch.setattr(bot, "role_for", role)
    monkeypatch.setattr(bot, "get_settings", lambda: s)
    monkeypatch.setattr(bot.secure_config, "set_encrypted_setting", set_setting)
    monkeypatch.setattr(bot, "_show_gas_wallet_admin", noop)

    async def failing():
        raise GasNetworkError("nope")

    monkeypatch.setattr(gas_networks, "verify_zksync_mainnet_readiness", failing)
    asyncio.run(bot.admin_gas_zksync_mainnet_toggle(Call()))
    assert writes == [] and "stays locked" in answers[-1]

    async def crashing():
        raise RuntimeError("boom")

    monkeypatch.setattr(gas_networks, "verify_zksync_mainnet_readiness", crashing)
    asyncio.run(bot.admin_gas_zksync_mainnet_toggle(Call()))
    assert writes == [] and "remain locked" in answers[-1]

    async def passing():
        return {}

    monkeypatch.setattr(gas_networks, "verify_zksync_mainnet_readiness", passing)
    asyncio.run(bot.admin_gas_zksync_mainnet_toggle(Call()))
    assert writes == [("GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED", True)]

    # Locking never needs the guard; only the zkSync flag is written.
    s.GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED = True
    asyncio.run(bot.admin_gas_zksync_mainnet_toggle(Call()))
    assert writes[-1] == ("GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED", False)
    assert {k for k, _ in writes} == {"GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED"}


@pytest.mark.parametrize("receipt", [
    {**GOOD_RECEIPT, "from": Account.create().address},            # someone else's tx
    {**GOOD_RECEIPT, "transactionHash": bytes.fromhex("cd" * 32)},  # receipt for another hash
    {k: v for k, v in GOOD_RECEIPT.items() if k != "from"},          # malformed: no sender
    {k: v for k, v in GOOD_RECEIPT.items() if k != "transactionHash"},
    {**GOOD_RECEIPT, "status": "garbage"},
    {**GOOD_RECEIPT, "from": "not-an-address"},
])
def test_toggle_guard_testnet_receipt_must_be_noyras_own_matching_tx(monkeypatch, ready, receipt):
    with pytest.raises(GasNetworkError, match="not a confirmed success"):
        verify(readiness_adapter(monkeypatch, test_receipt=receipt))


def test_toggle_guard_requires_testnet_wallet_configured(monkeypatch, ready):
    ready.GAS_MULTICHAIN_WALLETS_JSON = json.dumps({"zksync:mainnet": KEY_ACCOUNT.key.hex()})
    with pytest.raises(GasNetworkError, match="not configured"):
        verify(readiness_adapter(monkeypatch))
