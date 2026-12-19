import asyncio
import base64
import json
import os
from decimal import Decimal
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from app import gas_readiness as gr
from app import gas_sui
from app.gas_networks import GasNetworkError, NativeGasAdapter, NativeTransferEstimate, supported_native_assets
from app.gas_sui import (
    MIST, SUI_MAINNET_CHAIN_ID, SUI_TESTNET_CHAIN_ID, CoinRef, SuiNativeGasAdapter,
    build_transfer_bytes, decode_transfer, net_fee_mist, select_gas_coins, sign_transaction,
    transaction_digest, verify_signature,
)
from app.gas_wallets import _base58_encode, validate_non_evm_wallet

SEED = "11" * 32
OTHER_SEED = "22" * 32
SENDER = validate_non_evm_wallet("sui", SEED)
DEST = "0x" + "ab" * 32
COIN_DIGEST = "4hq8h7GTXgnX8epwQgYJDFF4ha8kmHpX9niomL5iGnnN"
SUMMARY = {"computationCost": "1000000", "storageCost": "1976000", "storageRebate": "987901", "nonRefundableStorageFee": "99"}
FEE = 1_000_000 + 1_976_000 - 987_901


def run(coro):
    return asyncio.run(coro)


def coin(n, balance, version=5):
    return CoinRef("0x" + f"{n:064x}", version, COIN_DIGEST, balance)


def chain_digest(chain_id):
    return _base58_encode(chain_id.to_bytes(4, "big") + b"\x01" * 28)


class FakeSui:
    """In-memory GraphQL backend. It records every executed transaction."""

    def __init__(self, coins=None, chain=SUI_TESTNET_CHAIN_ID, price=1000):
        self.coins = coins if coins is not None else [coin(1, 5 * 10**9)]
        self.chain, self.price = chain, price
        self.executed: list[bytes] = []
        self.simulated: list[bytes] = []
        self.execute_error = False
        self.fail_status = False
        self.checkpointed = True
        self.sim_summary = dict(SUMMARY)
        self.tx_override: dict = {}
        self.fetch_calls = 0

    async def graphql(self, query, variables=None, *, environment=None):
        variables = variables or {}
        if "chainIdentifier" in query:
            return {"chainIdentifier": chain_digest(self.chain)}
        if "coinBalance" in query:
            return {"address": {"balance": {"coinBalance": str(sum(c.balance for c in self.coins))}}}
        if "objects(" in query:
            nodes = [{"address": c.object_id, "version": c.version, "digest": c.digest,
                      "contents": {"json": {"balance": str(c.balance)}}} for c in self.coins]
            return {"address": {"objects": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}
        if "referenceGasPrice" in query:
            return {"epoch": {"referenceGasPrice": str(self.price)}}
        if "simulateTransaction" in query:
            tx = base64.b64decode(variables["t"]["bcs"]["value"])
            self.simulated.append(tx)
            return {"simulateTransaction": {"effects": {"status": "SUCCESS", "gasEffects": {"gasSummary": self.sim_summary}}}}
        if "executeTransaction" in query:
            if self.execute_error:
                raise GasNetworkError("Could not reach the selected Sui endpoint.")
            self.executed.append(base64.b64decode(variables["t"]))
            return {"executeTransaction": {"effects": {"digest": "x", "status": "SUCCESS"}}}
        if "transaction(digest" in query:
            self.fetch_calls += 1
            digest = variables["d"]
            for raw in self.executed:
                if transaction_digest(raw) == digest:
                    f = decode_transfer(raw)
                    effects = {
                        "digest": digest, "status": "FAILURE" if self.fail_status else "SUCCESS",
                        "checkpoint": {"sequenceNumber": "123"} if self.checkpointed else None,
                        "gasEffects": {"gasSummary": dict(SUMMARY)},
                        "balanceChanges": {"nodes": [
                            {"owner": {"address": f["recipient"]}, "coinType": {"repr": "0x2::sui::SUI"}, "amount": str(f["amount_mist"])},
                            {"owner": {"address": f["sender"]}, "coinType": {"repr": "0x2::sui::SUI"}, "amount": str(-(f["amount_mist"] + FEE))},
                        ]},
                    }
                    tx = {"digest": digest, "sender": {"address": f["sender"]}, "effects": effects}
                    tx.update(self.tx_override)
                    return {"transaction": tx}
            return {"transaction": None}
        raise AssertionError(f"unexpected query {query}")


@pytest.fixture
def sui(monkeypatch):
    fernet_key = Fernet.generate_key().decode()
    settings = SimpleNamespace(
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        GAS_NON_EVM_WALLETS_JSON=json.dumps({"sui:testnet": SEED, "sui:mainnet": OTHER_SEED}),
        WALLET_ENCRYPTION_KEY=fernet_key, super_admin_ids={1},
    )
    monkeypatch.setattr(gas_sui, "get_settings", lambda: settings)
    backend = FakeSui()
    adapter = SuiNativeGasAdapter()

    async def graphql(query, variables=None, *, environment=None):
        return await backend.graphql(query, variables, environment=environment)

    monkeypatch.setattr(adapter, "_graphql", graphql)

    async def stage(stage_name):
        backend.stages.append(stage_name)

    backend.stages = []
    backend.reserve_calls = []

    async def reserve(balance, amount, fee):
        backend.reserve_calls.append((balance, amount, fee))

    monkeypatch.setattr(adapter, "_stage", stage)
    monkeypatch.setattr(adapter, "_reserve", reserve)
    return SimpleNamespace(adapter=adapter, backend=backend, settings=settings)


def estimate(adapter, amount="0.5", dest=DEST):
    return run(adapter.estimate_transfer("SUI", dest, Decimal(amount), Decimal("2")))


# ----------------------------------------------------------------- wallet / identity

def test_registered_and_catalogue_stays_coming_soon():
    assert "SUI" in supported_native_assets()
    assert isinstance(NativeGasAdapter().sui, SuiNativeGasAdapter)
    import re
    source = open(os.path.join(os.path.dirname(__file__), "..", "app", "bot.py")).read()
    assert re.search(r'"SUI": \{[^}]*"enabled": False\}', source)


def test_key_validation_and_address_match(sui):
    assert sui.adapter.derived_address("testnet") == SENDER
    assert sui.adapter.derived_address("mainnet") == validate_non_evm_wallet("sui", OTHER_SEED) != SENDER
    with pytest.raises(GasNetworkError):
        sui.adapter.validate_private_key("zz")
    sui.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"sui:testnet": "0"})
    with pytest.raises(GasNetworkError, match="not configured"):
        sui.adapter.derived_address("testnet")
    sui.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"sui:testnet": "nothex"})
    with pytest.raises(GasNetworkError, match="invalid"):
        sui.adapter.derived_address("testnet")


@pytest.mark.parametrize("bad", ["", "0x1234", "0x" + "g" * 64, "ab" * 32, "0x" + "ab" * 33])
def test_destination_validation(sui, bad):
    with pytest.raises(GasNetworkError):
        sui.adapter.validate_destination(bad)
    assert sui.adapter.validate_destination("0x" + "AB" * 32) == DEST


def test_chain_identity_mismatch_blocks_estimate(sui):
    sui.backend.chain = SUI_MAINNET_CHAIN_ID  # testnet environment, mainnet endpoint
    with pytest.raises(GasNetworkError, match="reports chain"):
        estimate(sui.adapter)
    assert sui.backend.simulated == []


# ----------------------------------------------------------------- coins and fees

def test_gas_coin_selection_largest_first_and_insufficient():
    coins = [coin(1, 10), coin(2, 500), coin(3, 300), coin(4, 0)]
    assert [c.balance for c in select_gas_coins(coins, 600)] == [500, 300]
    assert [c.balance for c in select_gas_coins(coins, 500)] == [500]
    with pytest.raises(GasNetworkError, match="enough SUI"):
        select_gas_coins(coins, 811)
    many = [coin(i + 1, 1) for i in range(300)]
    with pytest.raises(GasNetworkError):
        select_gas_coins(many, 300)  # more than 250 payment objects is refused


def test_net_fee_and_budget_from_simulation(sui):
    assert net_fee_mist(SUMMARY) == FEE
    with pytest.raises(GasNetworkError):
        net_fee_mist({"computationCost": "1"})
    quote = estimate(sui.adapter)
    assert quote.gas_limit == int((1_000_000 + 1_976_000) * 1.2)
    assert quote.network_fee_native == Decimal(quote.gas_limit) / MIST
    assert quote.chain_id == SUI_TESTNET_CHAIN_ID and quote.wallet_address == SENDER
    assert quote.network_fee_usd == (quote.network_fee_native * 2).quantize(Decimal("0.00000001"))
    assert sui.backend.stages == ["quote"] and sui.backend.reserve_calls
    assert sui.backend.executed == []


def test_unaffordable_or_unrepresentable_amounts_are_refused(sui):
    with pytest.raises(GasNetworkError, match="enough SUI"):
        estimate(sui.adapter, "5")
    with pytest.raises(GasNetworkError, match="MIST"):
        estimate(sui.adapter, "0.0000000001")


# ----------------------------------------------------------------- payload and signing

def test_transaction_payload_round_trips_exactly():
    tx = build_transfer_bytes(SENDER, DEST, 123, [coin(1, 10**10), coin(2, 5)], 1000, 2_000_000)
    fields = decode_transfer(tx)
    assert fields["sender"] == SENDER and fields["recipient"] == DEST
    assert fields["amount_mist"] == 123 and fields["budget"] == 2_000_000 and fields["gas_price"] == 1000
    assert len(fields["gas_objects"]) == 2
    with pytest.raises(ValueError):
        decode_transfer(tx + b"\x00")


def test_signature_and_digest_match_the_sui_sdk():
    from pysui.sui.sui_common.txn_base import _SuiTransactionBase as Base
    from pysui.sui.sui_crypto import SuiKeyPair

    tx = build_transfer_bytes(SENDER, DEST, 123, [coin(1, 10**10)], 1000, 2_000_000)
    pair = SuiKeyPair.from_b64(base64.b64encode(b"\x00" + bytes.fromhex(SEED)).decode())
    assert sign_transaction(SEED, tx) == pair.new_sign_secure(base64.b64encode(tx).decode())
    assert transaction_digest(tx) == Base.digest_from_bytes(tx)
    assert verify_signature(sign_transaction(SEED, tx), tx) == SENDER
    with pytest.raises(ValueError):
        verify_signature(sign_transaction(SEED, tx), tx + b"\x00")


# ----------------------------------------------------------------- broadcast lifecycle

def broadcast(sui, quote, persisted, amount="0.5", dest=DEST):
    async def persist(tx_hash, encrypted):
        persisted.append((tx_hash, encrypted, list(sui.backend.executed)))

    return run(sui.adapter.broadcast_transfer("SUI", dest, Decimal(amount), quote, persist_before_broadcast=persist))


def test_signature_is_persisted_before_broadcast_and_settles_on_digest(sui):
    quote = estimate(sui.adapter)
    persisted = []
    result = broadcast(sui, quote, persisted)
    assert len(persisted) == 1 and persisted[0][2] == []  # nothing executed when it was persisted
    assert len(sui.backend.executed) == 1
    assert result.tx_hash == persisted[0][0] == transaction_digest(sui.backend.executed[0])
    assert result.network_fee_native == Decimal(FEE) / MIST <= quote.network_fee_native
    assert "secret" not in persisted[0][1] and SEED not in persisted[0][1]
    assert sui.backend.stages == ["quote", "broadcast"]
    bundle = sui.adapter._decrypt_bundle(persisted[0][1])
    assert transaction_digest(bundle[0]) == result.tx_hash


def test_ambiguous_broadcast_error_is_recovered_by_digest_without_second_transaction(sui):
    quote = estimate(sui.adapter)
    persisted = []
    sui.backend.execute_error = True
    with pytest.raises(GasNetworkError, match="awaiting finality") as err:
        sui.adapter._wait_orig = None
        broadcast_short(sui, quote, persisted)
    assert not err.value.definitive_failure  # never a refund signal
    assert len(persisted) == 1
    # recovery: same saved bytes are rebroadcast (idempotent) and matched by digest
    sui.backend.execute_error = False
    result = run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1], quote))
    assert result and result.tx_hash == persisted[0][0]
    assert len(sui.backend.executed) == 1
    assert transaction_digest(sui.backend.executed[0]) == persisted[0][0]


def broadcast_short(sui, quote, persisted):
    """Same as broadcast() with the finality wait shortened so the test does not sleep."""
    orig = sui.adapter._wait

    async def quick(digest, est, dest, amount_mist, env, timeout_seconds=90):
        return await orig(digest, est, dest, amount_mist, env, timeout_seconds=0)

    sui.adapter._wait = quick
    try:
        return broadcast(sui, quote, persisted)
    finally:
        sui.adapter._wait = orig


def test_not_yet_checkpointed_is_not_final(sui):
    quote = estimate(sui.adapter)
    sui.backend.checkpointed = False
    persisted = []
    with pytest.raises(GasNetworkError, match="awaiting finality"):
        broadcast_short(sui, quote, persisted)
    sui.backend.checkpointed = True
    assert run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1], quote))


def test_failed_transaction_is_definitive_and_accounts_the_fee(sui):
    quote = estimate(sui.adapter)
    sui.backend.fail_status = True
    with pytest.raises(GasNetworkError) as err:
        broadcast_short(sui, quote, [])
    assert err.value.definitive_failure and err.value.actual_network_fee_native == Decimal(FEE) / MIST


def test_fee_overrun_needs_manual_review(sui):
    quote = estimate(sui.adapter)
    cheap = NativeTransferEstimate(**{**quote.__dict__, "network_fee_native": Decimal(FEE - 1) / MIST})
    persisted = []
    broadcast(sui, quote, persisted)
    with pytest.raises(GasNetworkError) as err:
        run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1], cheap))
    assert err.value.manual_review and not err.value.definitive_failure


def test_simulated_fee_above_quote_refuses_before_signing(sui):
    quote = estimate(sui.adapter)
    sui.backend.sim_summary = {**SUMMARY, "computationCost": "3000000"}
    persisted = []
    with pytest.raises(GasNetworkError, match="beyond the confirmed quote"):
        broadcast(sui, quote, persisted)
    assert persisted == [] and sui.backend.executed == []


def test_balance_is_rechecked_before_signing_and_shortfall_blocks(sui, monkeypatch):
    quote = estimate(sui.adapter)
    sui.backend.coins = [coin(1, 10**8)]  # drained after the quote
    persisted = []
    with pytest.raises(GasNetworkError, match="enough SUI"):
        broadcast(sui, quote, persisted)
    assert persisted == [] and sui.backend.executed == []
    assert sui.backend.reserve_calls[-1][0] == 10**8


def test_receipt_must_match_digest_sender_and_amounts(sui):
    quote = estimate(sui.adapter)
    persisted = []
    broadcast(sui, quote, persisted)
    args = ("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1], quote)
    for override in (
        {"digest": "1" * 44},
        {"sender": {"address": "0x" + "cd" * 32}},
    ):
        sui.backend.tx_override = override
        with pytest.raises(GasNetworkError) as err:
            run(sui.adapter.reconcile_saved_transfer(*args))
        assert err.value.manual_review
    sui.backend.tx_override = {}
    assert run(sui.adapter.reconcile_saved_transfer(*args)).tx_hash == persisted[0][0]


def test_tampered_or_mismatched_saved_transaction_is_rejected(sui):
    quote = estimate(sui.adapter)
    persisted = []
    broadcast(sui, quote, persisted)
    h, enc, _ = persisted[0]
    with pytest.raises(GasNetworkError) as err:
        run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.4"), h, enc, quote))  # different amount
    assert err.value.manual_review
    with pytest.raises(GasNetworkError):
        run(sui.adapter.reconcile_saved_transfer("SUI", "0x" + "cd" * 32, Decimal("0.5"), h, enc, quote))
    with pytest.raises(GasNetworkError):
        run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), "other", enc, quote))
    with pytest.raises(GasNetworkError, match="authenticated"):
        run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), h, "garbage", quote))


def test_concurrent_reconcile_of_one_saved_order_never_creates_a_second_transaction(sui):
    quote = estimate(sui.adapter)
    persisted = []
    sui.backend.execute_error = True
    with pytest.raises(GasNetworkError):
        broadcast_short(sui, quote, persisted)
    sui.backend.execute_error = False

    async def both():
        args = ("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1], quote)
        return await asyncio.gather(*(sui.adapter.reconcile_saved_transfer(*args) for _ in range(3)))

    results = run(both())
    assert {r.tx_hash for r in results if r} <= {persisted[0][0]}
    assert {transaction_digest(raw) for raw in sui.backend.executed} == {persisted[0][0]}


# ----------------------------------------------------------------- mainnet invariant

def mainnet_quote(sui):
    sui.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    sui.backend.chain = SUI_MAINNET_CHAIN_ID
    return estimate(sui.adapter)


def test_mainnet_estimate_is_read_only_and_broadcast_is_refused_without_signing(sui):
    quote = mainnet_quote(sui)
    assert quote.chain_id == SUI_MAINNET_CHAIN_ID
    persisted = []
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are not permitted") as err:
        broadcast(sui, quote, persisted)
    assert err.value.definitive_failure
    assert persisted == [] and sui.backend.executed == []


def test_mainnet_reconcile_never_rebroadcasts(sui):
    quote = mainnet_quote(sui)
    sui.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = True
    sui.backend.chain = SUI_TESTNET_CHAIN_ID
    persisted = []
    sui.backend.execute_error = True
    with pytest.raises(GasNetworkError):
        broadcast_short(sui, estimate(sui.adapter), persisted)
    # a testnet-bundle presented to a mainnet environment is refused outright
    sui.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(GasNetworkError):
        run(sui.adapter.reconcile_saved_transfer("SUI", DEST, Decimal("0.5"), persisted[0][0], persisted[0][1],
                                                 NativeTransferEstimate(**{**quote.__dict__, "gas_limit": 1})))
    assert sui.backend.executed == []


def test_quote_for_other_network_is_refused_at_broadcast(sui):
    quote = estimate(sui.adapter)
    wrong = NativeTransferEstimate(**{**quote.__dict__, "chain_id": SUI_MAINNET_CHAIN_ID})
    with pytest.raises(GasNetworkError, match="different network"):
        broadcast(sui, wrong, [])


# ----------------------------------------------------------------- readiness integration

def test_sui_readiness_spec_and_probe_are_read_only():
    spec = gr.NETWORKS["sui"]
    assert spec.adapter_blocker is None
    assert spec.chain_ids == {"mainnet": SUI_MAINNET_CHAIN_ID, "testnet": SUI_TESTNET_CHAIN_ID}
    probe = gr.get_probe("sui")
    assert isinstance(probe, gr.SuiProbe)
    assert not any(hasattr(probe, name) for name in ("sign", "broadcast", "execute", "send"))
    for other in ("aptos", "inj", "near", "ada", "dot", "atom"):
        assert gr.get_probe(other) is None and gr.NETWORKS[other].adapter_blocker


def test_sui_probe_reads_identity_balance_fee_and_testnet_receipt(sui, monkeypatch):
    monkeypatch.setattr(gas_sui, "sui_native_gas_adapter", sui.adapter)
    probe = gr.SuiProbe()
    assert probe.derived_address("testnet") == SENDER
    assert run(probe.chain_identity("testnet")) == SUI_TESTNET_CHAIN_ID
    assert run(probe.native_balance("testnet")) == Decimal(5)
    assert run(probe.representative_fee("testnet", Decimal("0.1"))) == Decimal(int(2_976_000 * 1.2)) / MIST
    persisted = []
    quote = estimate(sui.adapter)
    broadcast(sui, quote, persisted)
    orig = sui.adapter._graphql

    async def with_checkpoint(query, variables=None, *, environment=None):
        if "checkpoint { sequenceNumber }" in query and "transaction(" not in query:
            return {"checkpoint": {"sequenceNumber": "140"}}
        return await orig(query, variables, environment=environment)

    sui.adapter._graphql = with_checkpoint
    verified = run(probe.verify_testnet_transaction(persisted[0][0], SENDER))
    assert verified == {"success": True, "hash": persisted[0][0], "sender": SENDER,
                        "confirmations": 17, "fee_native": Decimal(FEE) / MIST}
    assert gr._evidence_problems(
        {"test_only": True, "status": "completed", "signed_persisted": True, "actual_network_fee_native": Decimal(FEE) / MIST},
        verified, SENDER, persisted[0][0]) == ""
    # base58 digests are case sensitive
    assert gr._evidence_problems(
        {"test_only": True, "status": "completed", "signed_persisted": True, "actual_network_fee_native": Decimal(FEE) / MIST},
        verified, SENDER, persisted[0][0].swapcase()) != ""


def test_sui_stays_locked_by_default_and_needs_testnet_evidence(monkeypatch):
    settings = SimpleNamespace(super_admin_ids={1}, GAS_NATIVE_PURCHASES_TESTNET_ONLY=True, GAS_NETWORK_READINESS_JSON="{}")
    monkeypatch.setattr(gr, "get_settings", lambda: settings)

    async def empty_state():
        return gr._empty_state()

    monkeypatch.setattr(gr, "load_state", empty_state)
    for env_name in gr.ENVIRONMENTS:
        assert not gr.is_unlocked(gr.cached_state(), "sui", env_name)
        for stage in ("quote", "confirm", "sign", "broadcast", "rebroadcast", "settlement"):
            settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = env_name == "testnet"
            with pytest.raises(gr.ReadinessError):
                run(gr.guard("SUI", None, stage, telegram_id=222))  # non-admin, locked
    settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("SUI", None, "quote", telegram_id=1))  # even Super Admin: mainnet locked


def test_sui_schema_accepts_asset_and_catalogue_entry_is_disabled():
    import app.db as db
    assert open(db.__file__).read().count("'TRX','SUI')") == 2  # fresh schema and idempotent migration
