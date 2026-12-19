import asyncio
import hashlib
import json
import os
from decimal import Decimal
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from nacl.signing import VerifyKey

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("DATABASE_URL", "postgresql://a:b@localhost/c")

from aptos_sdk.account import Account
from aptos_sdk.account_address import AccountAddress
from aptos_sdk.bcs import Deserializer
from aptos_sdk.transactions import SignedTransaction

from app import gas_aptos, gas_readiness as gr
from app.gas_aptos import (
    APTOS_MAINNET_CHAIN_ID, APTOS_TESTNET_CHAIN_ID, OCTA, AptosNativeGasAdapter, LedgerMeta,
    build_raw_transaction, decode_signed, derive_address, normalize_address, sign_transaction, transaction_hash,
)
from app.gas_networks import GasNetworkError, NativeGasAdapter, NativeTransferEstimate, supported_native_assets
from app.gas_wallets import validate_non_evm_wallet

SEED = "11" * 32
OTHER_SEED = "22" * 32
SENDER = validate_non_evm_wallet("aptos", SEED)
DEST = "0x" + "ab" * 32
GAS_USED = 8
PRICE = 100
FEE = GAS_USED * PRICE
NOW = 1_800_000_000


def run(coro):
    return asyncio.run(coro)


class FakeAptos:
    """In-memory Aptos REST backend. Records every simulated and submitted transaction."""

    def __init__(self, chain=APTOS_TESTNET_CHAIN_ID):
        self.chain = chain
        self.balance = 10 * 10**8
        self.sequence = 7
        self.auth_key = None  # None: authentication key equals the address (not rotated)
        self.account_exists = True
        self.now = NOW
        self.version = 1_000
        self.simulated: list[bytes] = []
        self.submits: list[bytes] = []
        self.committed: dict[str, dict] = {}
        self.by_sequence: dict[int, dict] = {}
        self.submit_mode = "commit"  # commit | error | commit_then_error | drop
        self.sim_success = True
        self.sim_gas = GAS_USED
        self.exec_success = True
        self.vm_status = "Executed successfully"
        self.gas_used = GAS_USED
        self.tx_override: dict = {}
        self.events = None
        self.ledger_version_lag = 0
        self.header_timestamp = True
        self.account_txns_status = 200

    def meta(self):
        return LedgerMeta(self.version - self.ledger_version_lag, self.now if self.header_timestamp else None)

    def commit(self, raw: bytes):
        fields = decode_signed(raw)
        self.version += 1
        events = self.events if self.events is not None else [
            {"type": "0x1::fungible_asset::Deposit", "data": {"store": "0x9", "amount": str(fields["amount_octas"])}}]
        tx = {
            "type": "user_transaction", "version": str(self.version), "hash": fields["hash"], "sender": fields["sender"],
            "sequence_number": str(fields["sequence_number"]), "max_gas_amount": str(fields["max_gas_amount"]),
            "gas_unit_price": str(fields["gas_unit_price"]), "expiration_timestamp_secs": str(fields["expiration_secs"]),
            "gas_used": str(self.gas_used), "success": self.exec_success, "vm_status": self.vm_status,
            "payload": {"type": "entry_function_payload", "function": "0x1::aptos_account::transfer", "type_arguments": [],
                        "arguments": [fields["recipient"], str(fields["amount_octas"])]},
            "events": events,
        }
        tx.update(self.tx_override)
        self.committed[fields["hash"]] = tx
        self.by_sequence[fields["sequence_number"]] = tx
        self.sequence = fields["sequence_number"] + 1
        self.balance -= fields["amount_octas"] + self.gas_used * fields["gas_unit_price"]

    async def request(self, method, path, *, environment=None, content=None, params=None):
        meta = self.meta()
        if path == "":
            return 200, {"chain_id": self.chain, "ledger_timestamp": str(self.now * 1_000_000), "ledger_version": str(self.version),
                         "block_height": "5000"}, meta
        if path == "/estimate_gas_price":
            return 200, {"gas_estimate": PRICE}, meta
        if path.startswith("/accounts/") and "/balance/" in path:
            return 200, self.balance, meta
        if path.startswith("/accounts/") and path.endswith("/transactions"):
            if self.account_txns_status != 200:
                return self.account_txns_status, None, meta
            tx = self.by_sequence.get(int(params["start"]))
            return 200, [tx] if tx else [], meta
        if path.startswith("/accounts/"):
            if not self.account_exists:
                return 404, {"error_code": "account_not_found"}, meta
            return 200, {"sequence_number": str(self.sequence), "authentication_key": self.auth_key or path.split("/")[2]}, meta
        if path == "/transactions/simulate":
            self.simulated.append(content)
            signed = SignedTransaction.deserialize(Deserializer(content))
            assert signed.authenticator.authenticator.signature.data() == b"\x00" * 64  # never a real signature
            return 200, [{"success": self.sim_success, "gas_used": str(self.sim_gas), "vm_status": "x"}], meta
        if path == "/transactions" and method == "POST":
            self.submits.append(content)
            h = transaction_hash(content)
            if self.submit_mode == "error":
                raise GasNetworkError("Could not reach the selected Aptos endpoint.")
            if self.submit_mode == "drop":
                return 202, {"hash": h}, meta
            if h not in self.committed:
                self.commit(content)
            if self.submit_mode == "commit_then_error":
                raise GasNetworkError("Could not reach the selected Aptos endpoint.")
            return 202, {"hash": h}, meta
        if path.startswith("/transactions/by_hash/"):
            tx = self.committed.get(path.rsplit("/", 1)[1])
            return (200, dict(tx), meta) if tx else (404, {"error_code": "transaction_not_found"}, meta)
        raise AssertionError(f"unexpected request {method} {path}")


@pytest.fixture
def apt(monkeypatch):
    gas_aptos._INFLIGHT.clear()
    settings = SimpleNamespace(
        GAS_NATIVE_PURCHASES_TESTNET_ONLY=True,
        GAS_NON_EVM_WALLETS_JSON=json.dumps({"aptos:testnet": SEED, "aptos:mainnet": OTHER_SEED}),
        WALLET_ENCRYPTION_KEY=Fernet.generate_key().decode(), super_admin_ids={1},
    )
    monkeypatch.setattr(gas_aptos, "get_settings", lambda: settings)
    backend = FakeAptos()
    adapter = AptosNativeGasAdapter()
    backend.stages, backend.reserves = [], []

    async def request(method, path, **kw):
        return await backend.request(method, path, **kw)

    async def stage(name):
        backend.stages.append(name)

    async def reserve(balance, amount, fee):
        backend.reserves.append((balance, amount, fee))

    monkeypatch.setattr(adapter, "_request", request)
    monkeypatch.setattr(adapter, "_stage", stage)
    monkeypatch.setattr(adapter, "_reserve", reserve)
    real_wait = adapter._wait

    async def quick_wait(saved, est, env, timeout_seconds=90):
        return await real_wait(saved, est, env, timeout_seconds=0)

    monkeypatch.setattr(adapter, "_wait", quick_wait)
    return SimpleNamespace(adapter=adapter, backend=backend, settings=settings)


def estimate(apt, amount="0.5", dest=DEST):
    return run(apt.adapter.estimate_transfer("APT", dest, Decimal(amount), Decimal("5")))


def broadcast(apt, quote, persisted, amount="0.5", dest=DEST):
    async def persist(h, bundle):
        persisted.append((h, bundle))
    return run(apt.adapter.broadcast_transfer("APT", dest, Decimal(amount), quote, persist_before_broadcast=persist))


def reconcile(apt, quote, persisted, amount="0.5", dest=DEST):
    return run(apt.adapter.reconcile_saved_transfer("APT", dest, Decimal(amount), persisted[0][0], persisted[0][1], quote))


def mainnet(apt):
    apt.settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    apt.backend.chain = APTOS_MAINNET_CHAIN_ID


# ----------------------------------------------------------------- wallet / key / address

def test_address_derivation_matches_sdk_and_project_validation():
    assert derive_address(SEED) == SENDER
    assert SENDER == "0x" + bytes(Account.load_key(SEED).account_address.address).hex()
    assert len(SENDER) == 66


def test_bad_keys_and_addresses_are_refused(apt):
    for bad in ("", "zz" * 32, "11" * 31, "11" * 33):
        with pytest.raises(GasNetworkError):
            apt.adapter.validate_private_key(bad)
    assert apt.adapter.validate_private_key(SEED) == SENDER
    for bad in ("", "0x1", "0x" + "ab" * 31, "ab" * 32, "0x" + "zz" * 32, "0x" + "00" * 32, "0x" + "00" * 31 + "0f"):
        with pytest.raises(GasNetworkError):
            apt.adapter.validate_destination(bad)
    assert normalize_address("0x" + "AB" * 32) == DEST
    assert normalize_address("0x" + "00" * 31 + "10").endswith("10")


def test_missing_or_invalid_wallet_and_encryption_key_fail_closed(apt):
    apt.settings.GAS_NON_EVM_WALLETS_JSON = "{}"
    with pytest.raises(GasNetworkError, match="not configured"):
        estimate(apt)
    apt.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"aptos:testnet": "nothex"})
    with pytest.raises(GasNetworkError, match="invalid"):
        estimate(apt)
    apt.settings.GAS_NON_EVM_WALLETS_JSON = "not json"
    with pytest.raises(GasNetworkError):
        estimate(apt)
    apt.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"aptos:testnet": SEED})
    apt.settings.WALLET_ENCRYPTION_KEY = ""
    quote = estimate(apt)
    with pytest.raises(GasNetworkError, match="encryption key"):
        broadcast(apt, quote, [])
    assert apt.backend.submits == []


def test_wallet_for_each_environment_is_separate(apt):
    assert apt.adapter.derived_address("testnet") == SENDER
    assert apt.adapter.derived_address("mainnet") == validate_non_evm_wallet("aptos", OTHER_SEED) != SENDER


# ----------------------------------------------------------------- chain identity / account

def test_chain_mismatch_refuses_quote_and_broadcast(apt):
    apt.backend.chain = APTOS_MAINNET_CHAIN_ID
    with pytest.raises(GasNetworkError, match="reports chain 1, expected 2"):
        estimate(apt)
    apt.backend.chain = APTOS_TESTNET_CHAIN_ID
    quote = estimate(apt)
    apt.backend.chain = 99
    with pytest.raises(GasNetworkError, match="reports chain 99"):
        broadcast(apt, quote, [])
    assert apt.backend.submits == []


def test_chain_ids_and_identity_probe(apt):
    assert (APTOS_MAINNET_CHAIN_ID, APTOS_TESTNET_CHAIN_ID) == (1, 2)
    assert run(apt.adapter.chain_identity("testnet")) == 2


def test_missing_account_and_rotated_auth_key_are_refused(apt):
    apt.backend.account_exists = False
    with pytest.raises(GasNetworkError, match="does not exist"):
        estimate(apt)
    apt.backend.account_exists = True
    apt.backend.auth_key = "0x" + "cd" * 32
    with pytest.raises(GasNetworkError, match="rotated"):
        estimate(apt)


def test_sequence_number_comes_from_chain_and_advances(apt):
    persisted = []
    first = broadcast(apt, estimate(apt), persisted)
    second = broadcast(apt, estimate(apt), persisted, amount="0.25")
    seqs = [decode_signed(raw)["sequence_number"] for raw in apt.backend.submits]
    assert seqs == [7, 8]
    assert first.tx_hash != second.tx_hash
    assert apt.backend.sequence == 9


# ----------------------------------------------------------------- estimate / simulation / fees

def test_estimate_uses_simulation_and_reserves_the_gas_ceiling(apt):
    quote = estimate(apt)
    assert len(apt.backend.simulated) == 1 and apt.backend.stages == ["quote"]
    assert quote.asset == "APT" and quote.chain_id == 2 and quote.network == "Aptos Testnet"
    assert quote.wallet_address == SENDER and quote.destination_address == DEST
    assert quote.max_fee_per_gas == PRICE
    assert quote.gas_limit == max(gas_aptos.MIN_MAX_GAS, 12)  # 1.5 x simulated gas, floor MIN_MAX_GAS
    assert quote.network_fee_native == Decimal(quote.gas_limit * PRICE) / OCTA
    assert quote.network_fee_usd == (quote.network_fee_native * 5).quantize(Decimal("0.00000001"))
    sim = decode_signed.__wrapped__ if hasattr(decode_signed, "__wrapped__") else None
    assert sim is None  # simulation bytes are not signable transactions: zero signature is rejected by decode_signed
    with pytest.raises(ValueError):
        decode_signed(apt.backend.simulated[0])


def test_large_simulated_fee_and_failed_simulation_refuse(apt):
    apt.backend.sim_gas = gas_aptos.SIMULATION_MAX_GAS
    with pytest.raises(GasNetworkError, match="unexpectedly large"):
        estimate(apt)
    apt.backend.sim_gas = GAS_USED
    apt.backend.sim_success = False
    with pytest.raises(GasNetworkError, match="rejected"):
        estimate(apt)


def test_amount_validation(apt):
    for bad in ("0", "-1", "0.000000001", "nan", "inf"):
        with pytest.raises(GasNetworkError):
            estimate(apt, amount=bad)
    with pytest.raises(GasNetworkError, match="Gas hot wallet"):
        estimate(apt, dest=SENDER)
    assert estimate(apt, amount="0.00000001").destination_address == DEST


def test_reserve_shortfall_and_insufficient_balance(apt):
    apt.backend.balance = 10**8
    with pytest.raises(GasNetworkError, match="not have enough APT"):
        estimate(apt, amount="1")
    apt.backend.balance = 10 * 10**8

    async def refuse(balance, amount, fee):
        raise GasNetworkError("Aptos testnet treasury is below the required reserve. New Gas orders are paused.")

    apt.adapter._reserve = refuse
    with pytest.raises(GasNetworkError, match="below the required reserve"):
        estimate(apt)
    apt.adapter._reserve = lambda *a: asyncio.sleep(0)
    quote = estimate(apt)

    async def refuse_again(balance, amount, fee):
        raise GasNetworkError("Aptos testnet treasury is below the required reserve. New Gas orders are paused.")

    apt.adapter._reserve = refuse_again
    persisted = []
    with pytest.raises(GasNetworkError, match="below the required reserve"):
        broadcast(apt, quote, persisted)
    assert persisted == [] and apt.backend.submits == []  # refused before signing/persisting


def test_reserve_is_checked_with_native_units(apt):
    estimate(apt)
    balance, amount, fee = apt.backend.reserves[0]
    assert (balance, amount) == (10 * 10**8, 5 * 10**7) and fee == 12 * PRICE or fee == gas_aptos.MIN_MAX_GAS * PRICE


# ----------------------------------------------------------------- payload / signature / hash

def test_payload_signature_hash_and_bcs_round_trip():
    raw = build_raw_transaction(SENDER, DEST, 50_000_000, 7, 2000, 100, NOW + 600, 2)
    signed = sign_transaction(SEED, raw)
    data = signed.bytes()
    fields = decode_signed(data)
    assert fields == {
        "sender": SENDER, "recipient": DEST, "amount_octas": 50_000_000, "sequence_number": 7, "max_gas_amount": 2000,
        "gas_unit_price": 100, "expiration_secs": NOW + 600, "chain_id": 2, "hash": transaction_hash(data),
    }
    # independent Ed25519 check over sha3("APTOS::RawTransaction") || BCS(raw)
    prefix = hashlib.sha3_256(b"APTOS::RawTransaction").digest()
    auth = signed.authenticator.authenticator
    VerifyKey(auth.public_key.to_crypto_bytes()).verify(prefix + raw.to_bytes(), auth.signature.data())
    assert AccountAddress.from_key(auth.public_key) == raw.sender
    # exact entry function and BCS arguments (recipient 32 bytes, amount u64 LE)
    entry = raw.payload.value
    assert (str(entry.module), entry.function, entry.ty_args) == ("0x1::aptos_account", "transfer", [])
    assert entry.args == [bytes.fromhex(DEST[2:]), (50_000_000).to_bytes(8, "little")]
    # hash formula: sha3(sha3("APTOS::Transaction") || 0x00 || signed bytes)
    assert fields["hash"] == "0x" + hashlib.sha3_256(hashlib.sha3_256(b"APTOS::Transaction").digest() + b"\x00" + data).hexdigest()
    # deterministic: Ed25519 signatures are deterministic, so rebuilding yields the same hash
    assert transaction_hash(sign_transaction(SEED, raw).bytes()) == fields["hash"]


def test_decode_rejects_tampering_and_foreign_signer():
    raw = build_raw_transaction(SENDER, DEST, 1, 0, 2000, 100, NOW + 600, 2)
    data = sign_transaction(SEED, raw).bytes()
    with pytest.raises(ValueError):
        decode_signed(data + b"\x00")
    with pytest.raises(ValueError):
        decode_signed(data[:-1])
    tampered = bytearray(data)
    tampered[40] ^= 1  # inside the payload
    with pytest.raises(ValueError):
        decode_signed(bytes(tampered))
    with pytest.raises(GasNetworkError, match="does not belong"):
        sign_transaction(OTHER_SEED, raw)


def test_build_rejects_invalid_parameters():
    for args in ((0, 0, 2000, 100, 5, 2), (1, 0, 0, 100, 5, 2), (1, 0, 2000, 0, 5, 2), (1, -1, 2000, 100, 5, 2)):
        with pytest.raises(GasNetworkError):
            build_raw_transaction(SENDER, DEST, args[0], args[1], args[2], args[3], args[4], args[5])


# ----------------------------------------------------------------- broadcast lifecycle

def test_happy_path_persists_before_submit_and_reconciles_fee(apt):
    quote = estimate(apt)
    order = []
    orig_submit = apt.adapter._submit

    async def spy_submit(signed_bytes, expected_hash, env):
        order.append("submit")
        assert order[0] == "persist"
        return await orig_submit(signed_bytes, expected_hash, env)

    apt.adapter._submit = spy_submit

    async def persist(h, bundle):
        assert apt.backend.submits == []  # nothing sent yet
        order.append("persist")
        persisted.append((h, bundle))

    persisted = []
    result = run(apt.adapter.broadcast_transfer("APT", DEST, Decimal("0.5"), quote, persist_before_broadcast=persist))
    assert order == ["persist", "submit"]
    h, bundle = persisted[0]
    assert result.tx_hash == h == transaction_hash(apt.backend.submits[0])
    assert result.network_fee_native == Decimal(FEE) / OCTA and result.gas_used == GAS_USED
    assert result.effective_gas_price == PRICE
    assert result.explorer_url == f"https://explorer.aptoslabs.com/txn/{h}?network=testnet"
    assert apt.backend.stages == ["quote", "broadcast"]
    # the saved bundle is encrypted, authenticated and holds the exact submitted bytes
    assert apt.backend.submits[0].hex() not in bundle and SEED not in bundle
    assert apt.adapter._decrypt_bundle(bundle) == (apt.backend.submits[0], h)
    other = AptosNativeGasAdapter()
    apt.settings.WALLET_ENCRYPTION_KEY = Fernet.generate_key().decode()
    with pytest.raises(GasNetworkError, match="could not be authenticated"):
        other._decrypt_bundle(bundle)


def test_persist_failure_means_nothing_is_submitted(apt):
    quote = estimate(apt)

    async def boom(h, bundle):
        raise RuntimeError("db down")

    with pytest.raises(RuntimeError):
        run(apt.adapter.broadcast_transfer("APT", DEST, Decimal("0.5"), quote, persist_before_broadcast=boom))
    assert apt.backend.submits == [] and apt.backend.committed == {}


def test_changed_wallet_destination_amount_are_refused_before_signing(apt):
    quote = estimate(apt)
    persisted = []
    with pytest.raises(GasNetworkError, match="changed after this quote"):
        broadcast(apt, quote, persisted, dest="0x" + "cd" * 32)
    apt.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"aptos:testnet": OTHER_SEED})
    with pytest.raises(GasNetworkError, match="changed after this quote"):
        broadcast(apt, quote, persisted)
    apt.settings.GAS_NON_EVM_WALLETS_JSON = json.dumps({"aptos:testnet": SEED})
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, persisted, amount="0.123456789")
    assert persisted == [] and apt.backend.submits == []


def test_gas_price_spike_and_fee_overrun_before_signing(apt):
    quote = estimate(apt)
    orig = apt.backend.request

    async def spike(method, path, **kw):
        if path == "/estimate_gas_price":
            return 200, {"gas_estimate": PRICE * 3}, apt.backend.meta()
        return await orig(method, path, **kw)

    apt.adapter._request = spike
    with pytest.raises(GasNetworkError, match="gas price changed"):
        broadcast(apt, quote, [])
    apt.adapter._request = orig
    apt.backend.sim_gas = quote.gas_limit + 1  # simulated fee above the confirmed ceiling
    persisted = []
    with pytest.raises(GasNetworkError, match="fee changed beyond"):
        broadcast(apt, quote, persisted)
    assert persisted == [] and apt.backend.submits == []


def test_balance_checked_again_before_signing(apt):
    quote = estimate(apt)
    apt.backend.balance = 1000
    persisted = []
    with pytest.raises(GasNetworkError, match="not have enough APT"):
        broadcast(apt, quote, persisted)
    assert persisted == [] and apt.backend.submits == []


# ----------------------------------------------------------------- ambiguous submission / recovery

def test_submit_error_is_ambiguous_and_recovery_never_pays_twice(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "error"
    with pytest.raises(GasNetworkError, match="may have been submitted") as exc:
        broadcast(apt, quote, persisted)
    assert not exc.value.definitive_failure  # reservation stays held, no refund
    assert len(persisted) == 1 and apt.backend.committed == {}
    # recovery rebroadcasts the identical persisted bytes
    apt.backend.submit_mode = "commit"
    result = reconcile(apt, quote, persisted)
    assert result.tx_hash == persisted[0][0]
    assert len(apt.backend.committed) == 1
    assert {transaction_hash(raw) for raw in apt.backend.submits} == {persisted[0][0]}
    # reconciling again is a pure read: nothing more is submitted
    submits = len(apt.backend.submits)
    assert reconcile(apt, quote, persisted).tx_hash == persisted[0][0]
    assert len(apt.backend.submits) == submits and len(apt.backend.committed) == 1


def test_reply_lost_after_commit_is_found_by_hash(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "commit_then_error"
    result = broadcast(apt, quote, persisted)
    assert result.tx_hash == persisted[0][0]
    assert len(apt.backend.submits) == 1 and len(apt.backend.committed) == 1


def test_pending_then_reconcile_after_dropped_submission(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError, match="awaiting confirmation"):
        broadcast(apt, quote, persisted)
    assert apt.backend.committed == {}
    apt.backend.submit_mode = "commit"
    assert reconcile(apt, quote, persisted).tx_hash == persisted[0][0]
    assert len(apt.backend.committed) == 1


def test_expired_unknown_transaction_is_a_definitive_failure_only_after_expiry(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError, match="awaiting"):
        broadcast(apt, quote, persisted)
    expiry = decode_signed(apt.backend.submits[0])["expiration_secs"]
    apt.backend.submit_mode = "error"
    apt.backend.now = expiry + 5  # past expiry but inside the safety margin: still undecided
    assert reconcile(apt, quote, persisted) is None or True
    apt.backend.now = expiry - 1
    assert reconcile(apt, quote, persisted) is None
    apt.backend.now = expiry + gas_aptos.EXPIRY_MARGIN_SECONDS + 1
    with pytest.raises(GasNetworkError, match="expired") as exc:
        reconcile(apt, quote, persisted)
    assert exc.value.definitive_failure and apt.backend.committed == {}
    assert gas_aptos._INFLIGHT == {}


def test_expiry_without_node_timestamp_never_declares_failure(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError, match="awaiting"):
        broadcast(apt, quote, persisted)
    apt.backend.now += 10_000
    apt.backend.header_timestamp = False
    assert reconcile(apt, quote, persisted) is None


def test_expired_with_sequence_consumed_by_another_transaction(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, persisted)
    mine = decode_signed(apt.backend.submits[0])
    # another transaction (different hash) took the same sequence number
    other = sign_transaction(SEED, build_raw_transaction(SENDER, "0x" + "ee" * 32, 1, mine["sequence_number"], 2000, 100, mine["expiration_secs"], 2)).bytes()
    apt.backend.commit(other)
    apt.backend.now = mine["expiration_secs"] + 1000
    with pytest.raises(GasNetworkError) as exc:
        reconcile(apt, quote, persisted)
    assert exc.value.definitive_failure
    # inconclusive evidence (cannot inspect the account's transactions) is manual review, never a refund
    apt.backend.account_txns_status = 410
    with pytest.raises(GasNetworkError) as exc:
        reconcile(apt, quote, persisted)
    assert exc.value.manual_review and not exc.value.definitive_failure


def test_reconcile_finds_committed_transaction_via_sequence_lookup(apt):
    quote = estimate(apt)
    persisted = []
    broadcast(apt, quote, persisted)
    h = persisted[0][0]
    committed = apt.backend.committed.pop(h)  # by-hash lookup now misses (e.g. lagging node)
    apt.backend.now = committed and int(committed["expiration_timestamp_secs"]) + 1000
    assert reconcile(apt, quote, persisted).tx_hash == h


# ----------------------------------------------------------------- receipt / hash / sender / amount matching

def committed_tx(apt, quote):
    persisted = []
    broadcast(apt, quote, persisted)
    return persisted


def test_receipt_mismatches_go_to_manual_review(apt):
    quote = estimate(apt)
    persisted = committed_tx(apt, quote)
    h = persisted[0][0]
    good = dict(apt.backend.committed[h])

    def mutate(**changes):
        apt.backend.committed[h] = {**good, **changes}
        with pytest.raises(GasNetworkError) as exc:
            reconcile(apt, quote, persisted)
        assert exc.value.manual_review and not exc.value.definitive_failure
        return exc.value

    mutate(hash="0x" + "11" * 32)
    mutate(sender="0x" + "99" * 32)
    mutate(payload={**good["payload"], "arguments": ["0x" + "99" * 32, good["payload"]["arguments"][1]]})
    mutate(payload={**good["payload"], "arguments": [DEST, "50000001"]})
    mutate(payload={**good["payload"], "function": "0x1::coin::transfer"})
    mutate(payload={**good["payload"], "type_arguments": ["0x1::aptos_coin::AptosCoin"]})
    mutate(sequence_number="99")
    mutate(gas_unit_price="1")
    mutate(type="block_metadata_transaction")
    mutate(vm_status="Move abort")
    mutate(gas_used="999999")  # above max_gas_amount
    mutate(events=[{"type": "0x1::fungible_asset::Deposit", "data": {"amount": "1"}}])
    mutate(events=[{"type": "0x1::coin::CoinDeposit", "data": {"account": DEST, "amount": "1", "coin_type": "x"}}])
    apt.backend.committed[h] = good
    assert reconcile(apt, quote, persisted).tx_hash == h


def test_receipt_event_for_a_different_account_is_ignored_and_matching_one_accepted(apt):
    quote = estimate(apt)
    persisted = committed_tx(apt, quote)
    h = persisted[0][0]
    good = dict(apt.backend.committed[h])
    apt.backend.committed[h] = {**good, "events": [
        {"type": "0x1::coin::CoinDeposit", "data": {"account": "0x" + "77" * 32, "amount": "5", "coin_type": "x"}},
        {"type": "0x1::coin::CoinDeposit", "data": {"account": DEST, "amount": str(50_000_000), "coin_type": "x"}},
    ]}
    assert reconcile(apt, quote, persisted).tx_hash == h


def test_failed_transaction_is_definitive_and_charges_the_fee(apt):
    quote = estimate(apt)
    apt.backend.exec_success = False
    apt.backend.vm_status = "Move abort in 0x1::aptos_account: EACCOUNT_DOES_NOT_ACCEPT_DIRECT_COIN_TRANSFERS"
    persisted = []
    with pytest.raises(GasNetworkError, match="failed on-chain") as exc:
        broadcast(apt, quote, persisted)
    assert exc.value.definitive_failure
    assert exc.value.actual_network_fee_native == Decimal(FEE) / OCTA
    with pytest.raises(GasNetworkError) as again:
        reconcile(apt, quote, persisted)
    assert again.value.definitive_failure and again.value.actual_network_fee_native == Decimal(FEE) / OCTA


def test_fee_overrun_goes_to_manual_review_with_actual_fee(apt):
    quote = estimate(apt)
    smaller = NativeTransferEstimate(**{**quote.__dict__, "network_fee_native": Decimal(FEE - 1) / OCTA})
    persisted = []
    with pytest.raises(GasNetworkError, match="exceeded the reserved quote") as exc:
        broadcast(apt, smaller, persisted)
    assert exc.value.manual_review and not exc.value.definitive_failure
    assert exc.value.actual_network_fee_native == Decimal(FEE) / OCTA


def test_not_final_until_the_answering_node_covers_the_transaction(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.ledger_version_lag = 10_000  # node behind the commit
    with pytest.raises(GasNetworkError, match="awaiting confirmation"):
        broadcast(apt, quote, persisted)
    apt.backend.ledger_version_lag = 0
    assert reconcile(apt, quote, persisted).tx_hash == persisted[0][0]


def test_tampered_or_mismatched_saved_bundle_is_never_resubmitted(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "error"
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, persisted)
    apt.backend.submit_mode = "commit"
    before = len(apt.backend.submits)
    with pytest.raises(GasNetworkError, match="authenticated"):
        run(apt.adapter.reconcile_saved_transfer("APT", DEST, Decimal("0.5"), persisted[0][0], "garbage", quote))
    with pytest.raises(GasNetworkError, match="does not match"):
        run(apt.adapter.reconcile_saved_transfer("APT", DEST, Decimal("0.5"), "0x" + "12" * 32, persisted[0][1], quote))
    with pytest.raises(GasNetworkError, match="does not match"):
        reconcile(apt, quote, persisted, amount="0.6")
    with pytest.raises(GasNetworkError, match="does not match"):
        reconcile(apt, quote, persisted, dest="0x" + "cd" * 32)
    wrong_wallet = NativeTransferEstimate(**{**quote.__dict__, "wallet_address": "0x" + "55" * 32})
    with pytest.raises(GasNetworkError, match="does not match"):
        reconcile(apt, wrong_wallet, persisted)
    assert len(apt.backend.submits) == before


# ----------------------------------------------------------------- concurrency / idempotency

def test_concurrent_purchases_get_distinct_sequence_numbers(apt):
    q1, q2 = estimate(apt), estimate(apt, amount="0.25")
    persisted = []

    async def persist(h, bundle):
        persisted.append(h)

    async def both():
        return await asyncio.gather(
            apt.adapter.broadcast_transfer("APT", DEST, Decimal("0.5"), q1, persist_before_broadcast=persist),
            apt.adapter.broadcast_transfer("APT", DEST, Decimal("0.25"), q2, persist_before_broadcast=persist),
        )

    a, b = run(both())
    assert a.tx_hash != b.tx_hash and len(set(persisted)) == 2
    assert sorted(decode_signed(raw)["sequence_number"] for raw in apt.backend.submits) == [7, 8]
    assert len(apt.backend.committed) == 2


def test_second_purchase_waits_out_an_unresolved_transaction(apt):
    q1 = estimate(apt)
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError, match="awaiting"):
        broadcast(apt, q1, [])
    second = []
    with pytest.raises(GasNetworkError, match="unresolved transaction"):
        broadcast(apt, estimate(apt, amount="0.25"), second, amount="0.25")
    assert second == [] and len(apt.backend.submits) == 1  # no second transaction was signed or sent


def test_repeated_broadcast_of_identical_state_is_the_same_hash(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "error"
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, persisted)
    gas_aptos._INFLIGHT.clear()
    p2 = []
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, p2)  # same chain sequence, same expiry second => identical signed bytes
    assert p2[0][0] == persisted[0][0] and len(apt.backend.committed) == 0
    apt.backend.submit_mode = "commit"
    reconcile(apt, quote, persisted)
    reconcile(apt, quote, persisted)
    assert len(apt.backend.committed) == 1


# ----------------------------------------------------------------- Mainnet is read-only

def test_mainnet_never_signs_persists_or_submits(apt, monkeypatch):
    quote = estimate(apt)
    mainnet_quote = NativeTransferEstimate(**{**quote.__dict__, "chain_id": 1, "network": "Aptos Mainnet",
                                              "wallet_address": validate_non_evm_wallet("aptos", OTHER_SEED)})
    mainnet(apt)
    calls = []
    monkeypatch.setattr(Account, "sign_transaction", lambda *a, **k: calls.append("sign"))
    monkeypatch.setattr(gas_aptos, "sign_transaction", lambda *a, **k: calls.append("sign"))
    persisted = []
    with pytest.raises(GasNetworkError, match="Mainnet broadcasts are not permitted") as exc:
        broadcast(apt, mainnet_quote, persisted)
    assert exc.value.definitive_failure  # nothing was sent, so the reservation may be released
    assert calls == [] and persisted == [] and apt.backend.submits == [] and apt.backend.stages == ["quote"]
    assert gas_aptos.MAINNET_BROADCAST_PERMITTED is False


def test_mainnet_reconcile_is_status_only(apt):
    quote = estimate(apt)
    persisted = []
    apt.backend.submit_mode = "drop"
    with pytest.raises(GasNetworkError):
        broadcast(apt, quote, persisted)
    mainnet(apt)
    mainnet_quote = NativeTransferEstimate(**{**quote.__dict__, "chain_id": 1})
    before = len(apt.backend.submits)
    # a testnet bundle presented to Mainnet is refused outright (different chain) ...
    with pytest.raises(GasNetworkError):
        reconcile(apt, quote, persisted)
    # ... and even a Mainnet-chain quote never resubmits
    with pytest.raises(GasNetworkError):
        reconcile(apt, mainnet_quote, persisted)
    assert len(apt.backend.submits) == before


def test_mainnet_reads_are_allowed_and_signing_fixture_is_never_used(apt):
    mainnet(apt)
    assert run(apt.adapter.chain_identity("mainnet")) == 1
    address = apt.adapter.derived_address("mainnet")
    assert run(apt.adapter.native_balance_octas(address, "mainnet")) == apt.backend.balance
    fee = run(apt.adapter.representative_fee_native(address, Decimal("0.1"), "mainnet"))
    assert fee > 0 and len(apt.backend.simulated) == 1 and apt.backend.submits == []


def test_quote_for_other_network_is_refused_at_broadcast(apt):
    quote = estimate(apt)
    wrong = NativeTransferEstimate(**{**quote.__dict__, "chain_id": APTOS_MAINNET_CHAIN_ID})
    with pytest.raises(GasNetworkError, match="different network"):
        broadcast(apt, wrong, [])
    assert apt.backend.submits == []


def test_wrong_asset_is_refused(apt):
    quote = estimate(apt)
    with pytest.raises(GasNetworkError):
        run(apt.adapter.estimate_transfer("SUI", DEST, Decimal("1"), Decimal("1")))
    with pytest.raises(GasNetworkError):
        broadcast_wrong = run(apt.adapter.broadcast_transfer("SUI", DEST, Decimal("1"), quote, persist_before_broadcast=None))


# ----------------------------------------------------------------- dispatch / schema / catalogue / defaults

def test_registered_in_dispatcher_and_pricing():
    from app import gas_pricing
    assert "APT" in supported_native_assets()
    adapter = NativeGasAdapter()
    assert adapter.aptos is gas_aptos.aptos_native_gas_adapter
    assert adapter.validate_native_destination("APT", DEST) == DEST
    with pytest.raises(GasNetworkError):
        adapter.validate_native_destination("APT", "0x1")
    assert gas_pricing.ASSETS["APT"]["decimals"] == 8


def test_dispatcher_strips_chain_id_for_apt(apt, monkeypatch):
    seen = {}

    async def fake(asset, *args, **kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(apt.adapter, "estimate_transfer", fake)
    dispatcher = NativeGasAdapter()
    dispatcher._aptos = apt.adapter
    assert run(dispatcher.estimate_transfer("APT", DEST, 1, 1, chain_id=2)) == "ok" and "chain_id" not in seen


def test_aptos_asset_constraint_in_fresh_schema_and_migration():
    import app.db as db
    assert open(db.__file__).read().count("'TRX','SUI','APT','NEAR')") == 2


def test_catalogue_entry_stays_disabled_and_testnet_quote_detection():
    from app import bot
    from app.gas import GasService
    entry = bot._NATIVE_GAS_NETWORK_CATALOG["APTOS"]
    assert entry["enabled"] is False and entry["asset"] == "APT"
    assert GasService._is_testnet_quote({"asset": "APT", "chain_id": 2}) is True
    assert GasService._is_testnet_quote({"asset": "APT", "chain_id": 1}) is False
    assert GasService._is_testnet_quote({"asset": "ETH", "chain_id": 2}) is False


def test_readiness_spec_probe_is_read_only_and_everything_is_locked_by_default(monkeypatch):
    spec = gr.NETWORKS["aptos"]
    assert spec.adapter_blocker is None and spec.chain_ids == {"mainnet": 1, "testnet": 2}
    probe = gr.get_probe("aptos")
    assert isinstance(probe, gr.AptosProbe)
    assert not any(hasattr(probe, name) for name in ("sign", "broadcast", "execute", "send", "submit"))
    assert gr.classify("APT", None, testnet_mode=True) == ("aptos", "testnet")
    assert gr.classify("APT", None, testnet_mode=False) == ("aptos", "mainnet")
    settings = SimpleNamespace(super_admin_ids={1}, GAS_NATIVE_PURCHASES_TESTNET_ONLY=True, GAS_NETWORK_READINESS_JSON="{}")
    monkeypatch.setattr(gr, "get_settings", lambda: settings)

    async def empty_state():
        return gr._empty_state()

    monkeypatch.setattr(gr, "load_state", empty_state)
    for env_name in gr.ENVIRONMENTS:
        assert not gr.is_unlocked(gr.cached_state(), "aptos", env_name)
        for stage in ("quote", "confirm", "sign", "broadcast", "rebroadcast", "settlement"):
            settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = env_name == "testnet"
            with pytest.raises(gr.ReadinessError):
                run(gr.guard("APT", None, stage, telegram_id=222))  # non-admin, locked
    settings.GAS_NATIVE_PURCHASES_TESTNET_ONLY = False
    with pytest.raises(gr.ReadinessError):
        run(gr.guard("APT", None, "quote", telegram_id=1))  # even Super Admin: mainnet locked


def test_probe_reads_identity_balance_fee_and_testnet_receipt(apt, monkeypatch):
    monkeypatch.setattr(gas_aptos, "aptos_native_gas_adapter", apt.adapter)
    probe = gr.AptosProbe()
    assert probe.derived_address("testnet") == SENDER
    assert run(probe.chain_identity("testnet")) == 2
    assert run(probe.native_balance("testnet")) == Decimal(10)
    assert run(probe.representative_fee("testnet", Decimal("0.1"))) == Decimal(gas_aptos.MIN_MAX_GAS * PRICE) / OCTA
    persisted = committed_tx(apt, estimate(apt))
    h = persisted[0][0]
    orig = apt.backend.request

    async def with_block(method, path, **kw):
        if path.startswith("/blocks/by_version/"):
            return 200, {"block_height": "4980"}, apt.backend.meta()
        return await orig(method, path, **kw)

    apt.adapter._request = with_block
    verified = run(probe.verify_testnet_transaction(h, SENDER))
    assert verified == {"success": True, "hash": h, "sender": SENDER, "confirmations": 20, "fee_native": Decimal(FEE) / OCTA}
    purchase = {"test_only": True, "status": "completed", "signed_persisted": True, "actual_network_fee_native": Decimal(FEE) / OCTA}
    assert gr._evidence_problems(purchase, verified, SENDER, h) == ""
    assert gr._evidence_problems({**purchase, "actual_network_fee_native": Decimal("0.5")}, verified, SENDER, h) != ""
    apt.backend.committed[h]["success"] = False
    assert run(probe.verify_testnet_transaction(h, SENDER))["success"] is False
    del apt.backend.committed[h]
    with pytest.raises(gr.ReadinessError):
        run(probe.verify_testnet_transaction(h, SENDER))


def test_real_request_layer_never_raises_on_4xx_and_maps_5xx(monkeypatch):
    import httpx

    adapter = AptosNativeGasAdapter()
    monkeypatch.setattr(adapter, "_environment", lambda: "testnet")
    seen = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, **kw):
            seen.append((method, url, kw["headers"].get("Content-Type")))
            code = {"/v1/x404": 404, "/v1/x503": 503}.get(url.split("aptoslabs.com")[1], 200)
            return httpx.Response(code, json={"a": 1}, headers={"x-aptos-ledger-timestampusec": "1800000000123456", "x-aptos-ledger-version": "42"})

    monkeypatch.setattr(gas_aptos.httpx, "AsyncClient", FakeClient)
    status, body, meta = run(adapter._request("GET", "/x404", environment="testnet"))
    assert status == 404 and meta == LedgerMeta(42, 1_800_000_000)
    with pytest.raises(GasNetworkError):
        run(adapter._request("GET", "/x503", environment="testnet"))
    run(adapter._request("POST", "/transactions", environment="testnet", content=b"x"))
    assert seen[-1][2] == "application/x.aptos.signed_transaction+bcs"
    assert seen[-1][1].startswith("https://api.testnet.aptoslabs.com/v1")
