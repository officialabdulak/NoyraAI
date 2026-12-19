import asyncio
import os
import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import gas_networks, gas_readiness as gr
from app.config import Settings
from app.gas import GasError, GasService
import app.gas as gas_module

ADMIN, USER = 111, 222
WALLET = "0x1111111111111111111111111111111111111111"
TX = "0x" + "ab" * 32
NON_ZK = ["inj", "ada", "dot", "atom"]
LIVE = ["ETH", "BNB", "SOL", "TON", "OP", "BASE", "ARB", "POL", "AVAX", "CELO", "GNO", "MNT", "LINEA", "SCROLL",
        "MODE", "BLAST", "SONIC", "SEI", "OPBNB", "CRONOS", "BERACHAIN", "MONAD", "HYPEREVM", "TRX"]


class FakeTxn:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakeConn:
    """Models noyra_runtime_config row locking: FOR UPDATE is exclusive for the transaction."""

    def __init__(self, db):
        self.db = db
        self.held = False

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        if self.held:
            self.held = False
            self.db.lock.release()
        return False

    async def execute(self, sql, *args):
        if "gas_network_readiness_audit" in sql:
            self.db.audit.append(args)
        elif "ON CONFLICT(setting_key) DO UPDATE" in sql:
            self.db.value = args[1]
        elif "DO NOTHING" in sql and self.db.value is None:
            self.db.value = args[1]

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql and not self.held:
            await self.db.lock.acquire()
            self.held = True
        elif "FOR SHARE" in sql and not self.held:
            async with self.db.lock:  # a share lock waits for any writer, never blocks other readers
                pass
        if self.db.value is None:
            return None
        return {"encrypted_value": self.db.value}


class FakeDB:
    def __init__(self):
        self.value = None
        self.audit = []
        self.lock = asyncio.Lock()
        self.purchases = {}

    def acquire(self):
        return FakeAcquire(self)

    async def fetchrow(self, sql, *args):
        return self.purchases.get(str(args[0]).lower())


class FakeAcquire:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return FakeConn(self.db)

    async def __aexit__(self, *_):
        return False


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NOYRA_MASTER_KEY", "m" * 40)
    db = FakeDB()
    settings = SimpleNamespace(
        super_admin_ids={ADMIN},
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        GAS_NETWORK_READINESS_JSON="{}",
    )
    monkeypatch.setattr(gr, "get_settings", lambda: settings)
    monkeypatch.setattr(gr, "_pool", lambda: db)
    return SimpleNamespace(db=db, settings=settings)


class Probe:
    """Read-only fake probe. It has no sign or broadcast method by design."""

    def __init__(self, *, chain=None, balance="10", fee="0.001", address=WALLET, chain_error=None, wallet_error=None,
                 sender=WALLET, success=True, confirmations=50, tx_fee="0.0004", tx_hash=TX):
        self.chain, self.balance, self.fee, self.address = chain, Decimal(balance), Decimal(fee), address
        self.chain_error, self.wallet_error = chain_error, wallet_error
        self.verify = dict(success=success, hash=tx_hash, sender=sender, confirmations=confirmations, fee_native=Decimal(tx_fee))
        self.calls = []

    def derived_address(self, environment):
        if self.wallet_error:
            raise self.wallet_error
        return self.address

    async def chain_identity(self, environment):
        self.calls.append(("identity", environment))
        if self.chain_error:
            raise self.chain_error
        return self.chain if self.chain is not None else gr.NETWORKS["zksync"].chain_ids[environment]

    async def native_balance(self, environment):
        self.calls.append(("balance", environment))
        return self.balance

    async def representative_fee(self, environment, transfer):
        self.calls.append(("fee", environment))
        return self.fee

    async def verify_testnet_transaction(self, tx_hash, sender):
        self.calls.append(("verify", tx_hash))
        return self.verify


def run(coro):
    return asyncio.run(coro)


def purchase(**over):
    row = {"id": "q", "status": "completed", "test_only": True, "tx_hash": TX,
           "actual_network_fee_native": Decimal("0.0004"), "signed_persisted": True}
    row.update(over)
    return row


def configure(env, network="zksync", environment="testnet", reserve="1", transfer="0.5", address=WALLET):
    run(gr.set_config(network, environment, ADMIN, min_reserve=reserve, representative_transfer=transfer, expected_address=address))


def validated(env):
    env.db.purchases[TX] = purchase()
    configure(env, environment="testnet")
    run(gr.record_testnet_validation("zksync", ADMIN, TX, probe=Probe()))
    configure_mainnet = lambda: configure(env, environment="mainnet")
    configure_mainnet()
    env.settings.GAS_NETWORK_READINESS_JSON = ""  # state must come from the encrypted DB, not the cache


def unlock(network, environment, probe, actor=ADMIN):
    return run(gr.unlock(network, environment, actor, confirm=gr.unlock_phrase(network, environment), probe=probe))


# ------------------------------------------------------------ defaults and scope

def test_default_state_locks_every_network_and_environment(env):
    state = gr.cached_state()
    for key in gr.NETWORKS:
        for environment in gr.ENVIRONMENTS:
            assert not gr.is_unlocked(state, key, environment)
            assert not run(gr.evaluate(key, environment, state=state)).ready


def test_readiness_scope_includes_near_and_zksync_plus_six_unfinished_networks():
    assert {spec.catalogue_id for spec in gr.NETWORKS.values()} == {"ZKSYNC", "SUI", "APTOS", "INJ", "NEAR", "ADA", "DOT", "ATOM"}
    os.environ.setdefault("BOT_TOKEN", "test")
    from app import bot
    for spec in gr.NETWORKS.values():
        expected_enabled = spec.key in {"near", "zksync", "aptos"}
        assert bot._NATIVE_GAS_NETWORK_CATALOG[spec.catalogue_id]["enabled"] is expected_enabled


def test_no_new_railway_setting_is_a_secret_and_state_defaults_empty():
    assert Settings.model_fields["GAS_NETWORK_READINESS_JSON"].default == "{}"
    names = [n for n in Settings.model_fields if "READINESS" in n]
    assert names == ["GAS_NETWORK_READINESS_JSON"]


def test_unreadable_state_fails_closed(env):
    env.settings.GAS_NETWORK_READINESS_JSON = "not json"
    assert not gr.is_unlocked(gr.cached_state(), "zksync", "testnet")


# ------------------------------------------------------------ authorization

@pytest.mark.parametrize("actor", [USER, None, "abc", 0])
def test_only_super_admin_can_mutate(env, actor):
    with pytest.raises(gr.ReadinessError, match="Super Admin"):
        run(gr.unlock("zksync", "testnet", actor, confirm=gr.unlock_phrase("zksync", "testnet"), probe=Probe()))
    with pytest.raises(gr.ReadinessError, match="Super Admin"):
        run(gr.relock("zksync", "testnet", actor, confirm=gr.relock_phrase("zksync", "testnet")))
    with pytest.raises(gr.ReadinessError, match="Super Admin"):
        run(gr.set_config("zksync", "testnet", actor, min_reserve="1", representative_transfer="1", expected_address=WALLET))
    with pytest.raises(gr.ReadinessError, match="Super Admin"):
        run(gr.record_testnet_validation("zksync", actor, TX, probe=Probe()))
    assert env.db.value is None


def test_unlock_requires_explicit_confirmation_phrase(env):
    validated(env)
    for bad in ("", "yes", gr.unlock_phrase("zksync", "mainnet"), gr.relock_phrase("zksync", "testnet")):
        with pytest.raises(gr.ReadinessError, match="confirmation"):
            run(gr.unlock("zksync", "testnet", ADMIN, confirm=bad, probe=Probe()))
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


def test_unknown_network_or_environment_is_rejected(env):
    with pytest.raises(gr.ReadinessError):
        gr.spec_for("eth")
    with pytest.raises(gr.ReadinessError):
        gr.spec_for("sonic")
    with pytest.raises(gr.ReadinessError):
        gr.check_environment("devnet")


# ------------------------------------------------------------ fail-closed checks

def _eval(env, probe, environment="testnet"):
    return run(gr.evaluate("zksync", environment, state=run(gr.load_state()), probe=probe))


def test_unconfigured_pair_reports_exact_blocker(env):
    report = _eval(env, Probe())
    assert not report.ready and "reserve" in report.blocker


def test_missing_wallet_blocks(env):
    configure(env)
    report = _eval(env, Probe(wallet_error=RuntimeError("no wallet")))
    assert "wallet is not configured" in report.blocker and not report.ready


def test_wallet_address_mismatch_blocks(env):
    configure(env)
    report = _eval(env, Probe(address="0x2222222222222222222222222222222222222222"))
    assert "does not match the expected address" in report.blocker


def test_rpc_failure_blocks(env):
    configure(env)
    report = _eval(env, Probe(chain_error=TimeoutError("x")))
    assert "RPC" in report.blocker


@pytest.mark.parametrize("environment,wrong", [("testnet", 324), ("mainnet", 312), ("mainnet", 1)])
def test_chain_identity_mismatch_blocks(env, environment, wrong):
    configure(env, environment=environment)
    report = _eval(env, Probe(chain=wrong), environment)
    assert "expected" in report.blocker and not report.ready


def test_balance_read_failure_blocks(env):
    configure(env)
    probe = Probe()

    async def boom(*_):
        raise RuntimeError("rpc")

    probe.native_balance = boom
    assert "Could not read the native balance" in _eval(env, probe).blocker


def test_reserve_shortfall_blocks_and_reports_numbers(env):
    configure(env, reserve="1", transfer="0.5")
    report = _eval(env, Probe(balance="1.5", fee="0.2"))
    assert "below the required reserve" in report.blocker
    assert report.required_reserve == Decimal("1.7") and report.balance == Decimal("1.5")


def test_testnet_requires_real_e2e_validation_before_unlock(env):
    configure(env)
    probe = Probe()
    with pytest.raises(gr.ReadinessError, match="validation"):
        unlock("zksync", "testnet", probe)
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


@pytest.mark.parametrize("probe_kw,row_kw,text", [
    ({}, {"status": "reserved"}, "not a completed testnet purchase"),
    ({}, {"test_only": False}, "not a completed testnet purchase"),
    ({}, {"signed_persisted": False}, "signed transaction"),
    ({"success": False}, {}, "did not succeed"),
    ({"sender": "0x3333333333333333333333333333333333333333"}, {}, "not sent by the configured"),
    ({"confirmations": 1}, {}, "confirmations"),
    ({"tx_fee": "0.0009"}, {}, "fee accounting"),
    ({"tx_hash": "0x" + "cd" * 32}, {}, "receipt hash does not match"),
])
def test_each_e2e_evidence_stage_is_required(env, probe_kw, row_kw, text):
    configure(env)
    env.db.purchases[TX] = purchase(**row_kw)
    with pytest.raises(gr.ReadinessError, match=text):
        run(gr.record_testnet_validation("zksync", ADMIN, TX, probe=Probe(**probe_kw)))


def test_validation_uses_encrypted_database_state_not_stale_settings(env):
    configure(env)
    env.db.purchases[TX] = purchase()
    env.settings.GAS_NETWORK_READINESS_JSON = "{}"
    run(gr.record_testnet_validation("zksync", ADMIN, TX, probe=Probe()))
    state = run(gr.load_state())
    assert state["networks"]["zksync:testnet"]["validation"]["tx_hash"] == TX


def test_validation_without_a_noyra_purchase_is_rejected(env):
    configure(env)
    with pytest.raises(gr.ReadinessError, match="reconciliation"):
        run(gr.record_testnet_validation("zksync", ADMIN, TX, probe=Probe()))


def test_evidence_is_reverified_at_unlock_time(env):
    validated(env)
    env.db.purchases[TX] = purchase(status="refunded")
    with pytest.raises(gr.ReadinessError, match="not a completed"):
        unlock("zksync", "testnet", Probe())


def test_validated_testnet_unlocks_and_relocks(env):
    validated(env)
    unlock("zksync", "testnet", Probe())
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "zksync", "testnet")
    run(gr.relock("zksync", "testnet", ADMIN, confirm=gr.relock_phrase("zksync", "testnet")))
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")
    assert [a[2] for a in env.db.audit if a[3] == ADMIN][-2:] == ["unlock", "relock"]


def test_config_change_relocks_an_unlocked_pair(env):
    validated(env)
    unlock("zksync", "testnet", Probe())
    configure(env, reserve="2")
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


def test_funding_alone_never_unlocks(env):
    configure(env)
    _eval(env, Probe(balance="1000000"))
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


# ------------------------------------------------------------ independence

def test_mainnet_and_testnet_locks_are_independent(env):
    validated(env)
    unlock("zksync", "testnet", Probe())
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "zksync", "testnet")
    assert not gr.is_unlocked(state, "zksync", "mainnet")
    unlock("zksync", "mainnet", Probe())
    run(gr.relock("zksync", "testnet", ADMIN, confirm=gr.relock_phrase("zksync", "testnet")))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "zksync", "mainnet") and not gr.is_unlocked(state, "zksync", "testnet")


def test_networks_are_isolated_from_each_other(env):
    validated(env)
    unlock("zksync", "testnet", Probe())
    state = run(gr.load_state())
    for key in NON_ZK:
        for environment in gr.ENVIRONMENTS:
            assert not gr.is_unlocked(state, key, environment)


@pytest.mark.parametrize("key", NON_ZK)
def test_networks_without_a_safe_adapter_can_never_unlock(env, key):
    # Even a hand-forged unlocked state cannot create a ready or purchasable network.
    for environment in gr.ENVIRONMENTS:
        report = run(gr.evaluate(key, environment))
        assert not report.ready and "No safe native transfer adapter" in report.blocker
        with pytest.raises(gr.ReadinessError, match="No safe native transfer adapter"):
            unlock(key, environment, Probe())
        with pytest.raises(gr.ReadinessError, match="No safe native transfer adapter"):
            run(gr.set_config(key, environment, ADMIN, min_reserve="1", representative_transfer="1", expected_address="addr1"))
            unlock(key, environment, Probe())
        assert gr.get_probe(key) is None
    forged = {"rev": 1, "networks": {f"{key}:{e}": {"locked": False} for e in gr.ENVIRONMENTS}}
    env.settings.GAS_NETWORK_READINESS_JSON = __import__("json").dumps(forged)
    asset = gr.NETWORKS[key].asset
    for stage in ("quote", "confirm", "sign", "broadcast", "rebroadcast", "settlement"):
        with pytest.raises(gr.ReadinessError):
            run(gr.guard(asset, None, stage, telegram_id=ADMIN))


# ------------------------------------------------------------ mainnet no-broadcast

def test_mainnet_evaluation_and_unlock_never_sign_or_broadcast(env):
    validated(env)
    probe = Probe()
    unlock("zksync", "mainnet", probe)
    assert {c[0] for c in probe.calls} <= {"identity", "balance", "fee", "verify"}
    assert not [m for m in dir(probe) if "send" in m or "sign" in m or "broadcast" in m]
    source = Path(gr.__file__).read_text()
    for forbidden in ("send_raw_transaction", "sign_transaction", "broadcast_transfer", "sendTransaction"):
        assert forbidden not in source
    assert "def record_testnet_validation" in source
    with pytest.raises(TypeError):
        run(gr.record_testnet_validation("zksync", ADMIN, TX, "mainnet"))  # testnet-only by signature


def test_mainnet_requires_testnet_evidence(env):
    configure(env, environment="mainnet")
    with pytest.raises(gr.ReadinessError, match="testnet validation"):
        unlock("zksync", "mainnet", Probe())


# ------------------------------------------------------------ stage guards

def _unlock_testnet(env):
    validated(env)
    unlock("zksync", "testnet", Probe())


@pytest.mark.parametrize("stage", ["quote", "confirm", "sign", "broadcast", "rebroadcast"])
def test_locked_mainnet_blocks_every_new_stage_even_for_super_admin(env, stage):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("ETH", 324, stage, telegram_id=ADMIN))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard_chain_stage("ETH", 324, stage))


@pytest.mark.parametrize("stage", ["quote", "confirm", "sign", "broadcast", "settlement"])
def test_locked_testnet_blocks_non_admins(env, stage):
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("ETH", 312, stage, telegram_id=USER))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("ETH", 312, stage, telegram_id=None))


def test_locked_testnet_allows_only_super_admin_validation_purchases_in_testnet_mode(env):
    run(gr.guard("ETH", 312, "quote", telegram_id=ADMIN))
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("ETH", 312, "quote", telegram_id=ADMIN))


def test_unlock_does_not_change_mainnet_guard(env):
    _unlock_testnet(env)
    run(gr.guard("ETH", 312, "quote", telegram_id=USER))
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("ETH", 324, "quote", telegram_id=USER))


def test_reconcile_status_checks_and_settlement_of_broadcast_orders_survive_relock(env):
    run(gr.guard("ETH", 324, "reconcile"))
    run(gr.guard("ETH", 324, "settlement", telegram_id=USER, has_broadcast=True))
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("ETH", 324, "settlement", telegram_id=USER, has_broadcast=False))


def test_rebroadcast_needs_unlocked_pair_on_mainnet(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError):
        run(gr.guard_chain_stage("ETH", 324, "rebroadcast"))


@pytest.mark.parametrize("asset,chain", [("ETH", None), ("ETH", 1), ("ETH", 8453), ("ETH", 10), ("ETH", 42161), ("BNB", 56),
                                         ("SOL", None), ("TON", None), ("TRX", None), ("POL", 137), ("S", 146), ("SEI", 1329)])
def test_live_networks_are_never_gated(env, asset, chain):
    assert gr.classify(asset, chain) is None
    env.db.acquire = lambda: (_ for _ in ()).throw(AssertionError("live network touched readiness DB"))
    for stage in gr.STAGES:
        run(gr.guard(asset, chain, stage, telegram_id=USER))
        run(gr.guard_chain_stage(asset, chain, stage))
    run(gr.enforce_reserve(asset, chain, balance=Decimal(0), amount=Decimal(1), fee=Decimal(1)))


def test_live_catalogue_entries_are_untouched():
    from app import bot
    for key in LIVE:
        assert bot._NATIVE_GAS_NETWORK_CATALOG[key]["enabled"] is True, key
        spec = bot._NATIVE_GAS_NETWORK_CATALOG[key]
        assert gr.classify(spec["asset"], spec.get("chain_id")) is None, key
    for key in ("mainnet_lock_setting",):
        assert all(key not in n for cid, n in gas_networks._EXTRA_EVM_NETWORKS.items() if cid != 324)


# ------------------------------------------------------------ reserve enforcement

def test_reserve_shortfall_relocks_unlocked_pair_and_blocks_new_orders(env):
    _unlock_testnet(env)
    with pytest.raises(gr.ReadinessError, match="below the required reserve"):
        run(gr.enforce_reserve("ETH", 312, balance=Decimal("1.05"), amount=Decimal("0.1"), fee=Decimal("0.01")))
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")
    assert any(a[2] == "auto_relock" for a in env.db.audit)
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("ETH", 312, "quote", telegram_id=USER))


def test_sufficient_balance_keeps_pair_unlocked(env):
    _unlock_testnet(env)
    run(gr.enforce_reserve("ETH", 312, balance=Decimal("5"), amount=Decimal("0.1"), fee=Decimal("0.01")))
    assert gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


def test_reserve_enforcement_for_other_environment_does_not_relock_mainnet(env):
    _unlock_testnet(env)
    unlock("zksync", "mainnet", Probe())
    with pytest.raises(gr.ReadinessError):
        run(gr.enforce_reserve("ETH", 312, balance=Decimal("0"), amount=Decimal("0.1"), fee=Decimal("0.01")))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "zksync", "mainnet") and not gr.is_unlocked(state, "zksync", "testnet")


# ------------------------------------------------------------ concurrency

def test_unlock_loses_to_a_concurrent_relock_or_config_change(env):
    _unlock_testnet(env)
    run(gr.relock("zksync", "testnet", ADMIN, confirm=gr.relock_phrase("zksync", "testnet")))

    class Slow(Probe):
        async def native_balance(self, environment):
            # A concurrent config change lands while the unlock's checks are running.
            await gr.set_config("zksync", "testnet", ADMIN, min_reserve="1", representative_transfer="0.5", expected_address=WALLET)
            return await super().native_balance(environment)

    with pytest.raises(gr.ReadinessError, match="changed while checks were running"):
        unlock("zksync", "testnet", Slow())
    assert not gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


def test_concurrent_unlocks_serialise_and_leave_a_consistent_state(env):
    validated(env)

    async def both():
        return await asyncio.gather(
            gr.unlock("zksync", "testnet", ADMIN, confirm=gr.unlock_phrase("zksync", "testnet"), probe=Probe()),
            gr.unlock("zksync", "testnet", ADMIN, confirm=gr.unlock_phrase("zksync", "testnet"), probe=Probe()),
            return_exceptions=True,
        )

    results = run(both())
    assert sum(isinstance(r, gr.ReadinessError) for r in results) <= 1
    assert gr.is_unlocked(run(gr.load_state()), "zksync", "testnet")


def test_purchase_guard_waits_for_a_concurrent_relock(env):
    _unlock_testnet(env)

    async def scenario():
        order = []
        async with env.db.acquire() as writer:
            async with writer.transaction():
                await writer.fetchrow("SELECT ... FOR UPDATE")  # relock in progress holds the row
                async def purchase_side():
                    async with env.db.acquire() as conn:
                        order.append("guard-start")
                        try:
                            await gr.guard("ETH", 312, "confirm", telegram_id=USER, conn=conn)
                            order.append("allowed")
                        except gr.ReadinessError:
                            order.append("blocked")
                task = asyncio.create_task(purchase_side())
                await asyncio.sleep(0)
                order.append("writer-commits-relock")
                state = await gr._read_state_row(writer, lock="update")
                state["networks"]["zksync:testnet"]["locked"] = True
                await gr._write_state_row(writer, state)
        await task
        return order

    # The guard's FOR SHARE read waits for the writer, then sees LOCKED and refuses.
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    order = run(scenario())
    assert order[-1] == "blocked"


# ------------------------------------------------------------ purchase service wiring

class SvcConn:
    def __init__(self, quote):
        self.quote = quote
        self.updated = False

    def transaction(self):
        return FakeTxn(None)

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql:
            return self.quote
        self.updated = True
        return {**self.quote, "status": "reserved"}

    async def execute(self, *a):
        pass

    async def fetchval(self, *a):
        return 0


class SvcPool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        outer = self

        class Ctx:
            async def __aenter__(self_inner):
                return outer.conn

            async def __aexit__(self_inner, *_):
                return False

        return Ctx()


def _quote(chain_id=324):
    import uuid
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    return {"id": uuid.uuid4(), "status": "quoted", "asset": "ETH", "chain_id": chain_id,
            "expires_at": now + timedelta(minutes=5), "session_expires_at": now + timedelta(minutes=5),
            "total_debit_usd": Decimal("1"), "payment_reference": None, "tx_hash": None}


@pytest.mark.parametrize("method", ["begin_native_payment", "reserve_purchase"])
def test_service_confirmation_is_refused_for_a_locked_network(env, monkeypatch, method):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    quote = _quote(324)
    conn = SvcConn(quote)
    monkeypatch.setattr(gas_module, "pool", lambda: SvcPool(conn))
    # route the guard's row read through a connection that returns the (empty) readiness row
    real_read = gr._read_state_row

    async def read(_conn, *, lock):
        return await real_read(FakeConn(env.db), lock=lock)

    monkeypatch.setattr(gr, "_read_state_row", read)
    with pytest.raises(GasError, match="locked"):
        run(getattr(GasService(), method)(5, str(quote["id"])))
    assert not conn.updated


def test_service_quote_persist_is_refused_for_a_locked_network(env, monkeypatch):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    monkeypatch.setattr(gas_module, "pool", lambda: (_ for _ in ()).throw(AssertionError("must not insert")))
    quote = SimpleNamespace(asset="ETH")
    with pytest.raises(GasError, match="locked"):
        run(GasService().persist_purchase_quote(5, quote, "0xabc", chain_id=324))


def test_broadcast_persist_is_rolled_back_for_a_locked_network(env, monkeypatch):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    row = _quote(324)
    conn = SvcConn(row)
    monkeypatch.setattr(gas_module, "pool", lambda: SvcPool(conn))
    real_read = gr._read_state_row

    async def read(_conn, *, lock):
        return await real_read(FakeConn(env.db), lock=lock)

    monkeypatch.setattr(gr, "_read_state_row", read)
    with pytest.raises(GasError, match="locked"):
        run(GasService().mark_purchase_broadcast(5, str(row["id"]), TX, "enc"))


# ------------------------------------------------------------ adapter wiring

def test_evm_adapter_hooks_are_noops_for_live_chains(env):
    run(gas_networks._readiness_stage("ETH", 8453, "broadcast"))
    run(gas_networks._readiness_reserve("ETH", 8453, 0, 10**18, 10**17))


def test_evm_adapter_refuses_locked_mainnet_and_maps_error(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gas_networks.GasNetworkError, match="locked"):
        run(gas_networks._readiness_stage("ETH", 324, "broadcast"))


def test_schema_has_idempotent_audit_table():
    from app.db import MIGRATIONS, SCHEMA
    assert re.search(r"CREATE TABLE IF NOT EXISTS gas_network_readiness_audit", SCHEMA + MIGRATIONS)


def test_zksync_probe_reads_only_and_checks_each_environment(monkeypatch):
    from eth_account import Account

    account = Account.create()
    sent = []

    class Eth:
        chain_id = 312
        block_number = 1000
        gas_price = 45_250_000

        def get_balance(self, _):
            return 2 * 10**18

        def estimate_gas(self, _):
            return 0x2b75f

        def get_transaction_receipt(self, _):
            return {"status": 1, "transactionHash": bytes.fromhex(TX[2:]), "from": account.address,
                    "blockNumber": 900, "gasUsed": 100, "effectiveGasPrice": 10}

        def get_transaction(self, _):
            return {"chainId": 312, "to": WALLET, "value": 10**17}

        def send_raw_transaction(self, raw):
            sent.append(raw)

    w3 = SimpleNamespace(eth=Eth())

    async def fake_web3(self, asset, cid=None, *, readiness_check=False):
        assert readiness_check is True
        return w3, gas_networks._network_config("ETH", cid)

    monkeypatch.setattr(gas_networks.EvmNativeGasAdapter, "_web3", fake_web3)
    monkeypatch.setattr(gas_networks, "_hot_account", lambda n=None: account)
    probe = gr.get_probe("zksync")
    assert probe.derived_address("testnet") == account.address
    assert run(probe.chain_identity("testnet")) == 312
    assert run(probe.native_balance("testnet")) == Decimal(2)
    assert run(probe.representative_fee("testnet", Decimal("0.01"))) > 0
    verified = run(probe.verify_testnet_transaction(TX, account.address))
    assert verified["success"] and verified["confirmations"] == 101 and verified["fee_native"] == Decimal(1000) / Decimal(10**18)
    assert sent == []


def test_near_finality_evidence_uses_protocol_finality_and_exact_transfer():
    purchase = {
        "asset": "NEAR",
        "status": "completed",
        "test_only": True,
        "signed_persisted": True,
        "destination_address": "receiver.near",
        "native_amount": "1.25",
        "actual_network_fee_native": "0.0002",
    }
    chain = {
        "hash": "near-tx-hash",
        "success": True,
        "finality_verified": True,
        "sender": "noyra.near",
        "receiver": "receiver.near",
        "amount_native": Decimal("1.25"),
        "confirmations": 0,
        "fee_native": Decimal("0.0002"),
    }
    assert gr._evidence_problems(purchase, chain, "noyra.near", "near-tx-hash") == ""


def test_near_readiness_rejects_non_final_validation_transaction():
    purchase = {
        "asset": "NEAR",
        "status": "completed",
        "test_only": True,
        "signed_persisted": True,
        "destination_address": "receiver.near",
        "native_amount": "1",
        "actual_network_fee_native": "0.0002",
    }
    chain = {
        "hash": "near-tx-hash",
        "success": True,
        "finality_verified": False,
        "sender": "noyra.near",
        "receiver": "receiver.near",
        "amount_native": Decimal("1"),
        "fee_native": Decimal("0.0002"),
    }
    assert "FINAL execution" in gr._evidence_problems(purchase, chain, "noyra.near", "near-tx-hash")


def test_near_network_identity_and_probe_are_configured():
    assert gr.NETWORKS["near"].chain_ids == {"mainnet": "mainnet", "testnet": "testnet"}
    assert gr.NETWORKS["near"].adapter_blocker is None
    assert isinstance(gr.get_probe("near"), gr.NearProbe)
    assert gr.classify("NEAR", -1, testnet_mode=True) == ("near", "testnet")
    assert gr.classify("NEAR", 0, testnet_mode=False) == ("near", "mainnet")


def test_near_testnet_quote_uses_distinct_persisted_environment_id():
    assert GasService._is_testnet_quote({"asset": "NEAR", "chain_id": -1})
    assert not GasService._is_testnet_quote({"asset": "NEAR", "chain_id": 0})



def test_manual_aptos_toggles_skip_readiness_config_and_are_independent(env):
    run(gr.set_manual_enabled("aptos", "testnet", ADMIN, True))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "aptos", "testnet")
    assert not gr.is_unlocked(state, "aptos", "mainnet")
    run(gr.enforce_reserve("APT", None, balance=Decimal("1"), amount=Decimal("0.5"), fee=Decimal("0.1")))
    run(gr.set_manual_enabled("aptos", "mainnet", ADMIN, True))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "aptos", "mainnet")
    run(gr.set_manual_enabled("aptos", "testnet", ADMIN, False))
    state = run(gr.load_state())
    assert not gr.is_unlocked(state, "aptos", "testnet")
    assert gr.is_unlocked(state, "aptos", "mainnet")


def test_manual_aptos_lock_cannot_be_bypassed_by_testnet_admin_exception(env):
    run(gr.set_manual_enabled("aptos", "testnet", ADMIN, False))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("APT", None, "quote", telegram_id=ADMIN))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard_chain_stage("APT", None, "quote"))


def test_manual_aptos_mainnet_is_locked_until_super_admin_enables_it(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("APT", None, "quote", telegram_id=ADMIN))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard_chain_stage("APT", None, "broadcast"))
    run(gr.set_manual_enabled("aptos", "mainnet", ADMIN, True))
    run(gr.guard("APT", None, "quote", telegram_id=USER))
    run(gr.guard_chain_stage("APT", None, "broadcast"))


def test_manual_toggle_scope_keeps_zksync_testnet_unavailable(env):
    with pytest.raises(gr.ReadinessError):
        run(gr.set_manual_enabled("zksync", "testnet", ADMIN, True))



def test_manual_near_toggles_skip_readiness_config_and_are_independent(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = True
    run(gr.set_manual_enabled("near", "testnet", ADMIN, True))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "near", "testnet")
    assert not gr.is_unlocked(state, "near", "mainnet")
    run(gr.enforce_reserve("NEAR", -1, balance=Decimal("2"), amount=Decimal("0.5"), fee=Decimal("0.1")))
    run(gr.set_manual_enabled("near", "mainnet", ADMIN, True))
    state = run(gr.load_state())
    assert gr.is_unlocked(state, "near", "mainnet")
    run(gr.set_manual_enabled("near", "testnet", ADMIN, False))
    state = run(gr.load_state())
    assert not gr.is_unlocked(state, "near", "testnet")
    assert gr.is_unlocked(state, "near", "mainnet")


def test_manual_near_lock_cannot_be_bypassed_by_testnet_admin_exception(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = True
    run(gr.set_manual_enabled("near", "testnet", ADMIN, False))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("NEAR", -1, "quote", telegram_id=ADMIN, testnet_mode=True))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard_chain_stage("NEAR", -1, "quote"))


def test_manual_near_mainnet_is_locked_until_super_admin_enables_it(env):
    env.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard("NEAR", 0, "quote", telegram_id=ADMIN, testnet_mode=False))
    with pytest.raises(gr.ReadinessError, match="locked"):
        run(gr.guard_chain_stage("NEAR", 0, "broadcast"))
    run(gr.set_manual_enabled("near", "mainnet", ADMIN, True))
    run(gr.guard("NEAR", 0, "quote", telegram_id=USER, testnet_mode=False))
    run(gr.guard_chain_stage("NEAR", 0, "broadcast"))
