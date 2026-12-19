"""Super Admin readiness and unlock controls for Coming Soon native Gas networks.

Scope: ZKSYNC, SUI, APTOS, INJ, NEAR, ADA, DOT, ATOM only. Every (network,
environment) pair is LOCKED by default and unlocked only by a Super Admin after
read-only, fail-closed checks. Networks already live in the catalogue are not
listed here and are never touched by any guard in this module.

State lives in Neon as one AES-GCM encrypted runtime setting
(GAS_NETWORK_READINESS_JSON, stored via app.secure_config's cipher and the
existing noyra_runtime_config table). Private keys stay in the existing
encrypted wallet settings; this module only derives public addresses.

Nothing here signs or broadcasts. Mainnet readiness is read-only by construction:
chain probes expose no signing or broadcast method.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from .config import get_settings

logger = logging.getLogger(__name__)

SETTING_KEY = "GAS_NETWORK_READINESS_JSON"
ENVIRONMENTS = ("mainnet", "testnet")
STAGES = ("quote", "confirm", "sign", "broadcast", "rebroadcast", "reconcile", "settlement")
TESTNET_CONFIRMATIONS = 12


class ReadinessError(RuntimeError):
    """A readiness operation was refused. The message is operator-safe (no secrets)."""


@dataclass(frozen=True)
class NetworkSpec:
    key: str
    catalogue_id: str
    name: str
    asset: str
    chain_ids: dict[str, int | str | None]
    # Exact blocker per environment when no safe, complete adapter exists.
    adapter_blocker: str | None


_NO_ADAPTER = (
    "No safe native transfer adapter exists: {need}. Probes and wallet validation do not count as transfer support."
)

NETWORKS: dict[str, NetworkSpec] = {
    "zksync": NetworkSpec("zksync", "ZKSYNC", "zkSync Era", "ETH", {"mainnet": 324, "testnet": 312}, None),
    # Sui chain IDs are the first four bytes of the genesis checkpoint digest (mainnet 35834a8a, testnet 4c78adac).
    "sui": NetworkSpec("sui", "SUI", "Sui", "SUI", {"mainnet": 0x35834A8A, "testnet": 0x4C78ADAC}, None),
    "aptos": NetworkSpec("aptos", "APTOS", "Aptos", "APT", {"mainnet": 1, "testnet": 2}, None),
    "inj": NetworkSpec("inj", "INJ", "Injective", "INJ", {"mainnet": None, "testnet": None}, _NO_ADAPTER.format(
        need="Cosmos-SDK protobuf signing with eth_secp256k1, account number and sequence, simulation fees; no wallet storage or RPC probe either")),
    # NEAR's authoritative chain identity is the protocol chain_id string.
    "near": NetworkSpec("near", "NEAR", "NEAR Protocol", "NEAR", {"mainnet": "mainnet", "testnet": "testnet"}, None),
    "ada": NetworkSpec("ada", "ADA", "Cardano", "ADA", {"mainnet": None, "testnet": None}, _NO_ADAPTER.format(
        need="UTXO selection, CBOR transaction build, min-ADA and fee calculation, Ed25519 signing, UTXO-aware recovery; no wallet storage or RPC probe either")),
    "dot": NetworkSpec("dot", "DOT", "Polkadot", "DOT", {"mainnet": None, "testnet": None}, _NO_ADAPTER.format(
        need="SCALE extrinsic encoding, metadata and runtime version, existential deposit, fee query; no wallet storage or RPC probe either")),
    "atom": NetworkSpec("atom", "ATOM", "Cosmos Hub", "ATOM", {"mainnet": None, "testnet": None}, _NO_ADAPTER.format(
        need="Protobuf SignDoc signing, account number and sequence, gas simulation, tx-hash recovery; no wallet storage or RPC probe either")),
}
# Aptos chain IDs (1 mainnet, 2 testnet) come from the Aptos node `chain_id` field (verified read-only).

_ASSET_TO_KEY = {spec.asset: spec.key for spec in NETWORKS.values() if spec.key != "zksync"}
_ZKSYNC_CHAIN_ENV = {324: "mainnet", 312: "testnet"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def spec_for(network: str) -> NetworkSpec:
    spec = NETWORKS.get(str(network or "").strip().lower())
    if not spec:
        raise ReadinessError("This network is not part of the Gas readiness rollout.")
    return spec


def check_environment(environment: str) -> str:
    env = str(environment or "").strip().lower()
    if env not in ENVIRONMENTS:
        raise ReadinessError("Environment must be mainnet or testnet.")
    return env


def is_super_admin(actor_id: Any) -> bool:
    try:
        return int(actor_id) in get_settings().super_admin_ids
    except (TypeError, ValueError):
        return False


def _require_super_admin(actor_id: Any) -> int:
    if not is_super_admin(actor_id):
        raise ReadinessError("Super Admin access is required.")
    return int(actor_id)


def classify(asset: str, chain_id: int | None, *, testnet_mode: bool | None = None) -> tuple[str, str] | None:
    """Return (network_key, environment) when a quote belongs to a gated network, else None.

    Only zkSync Era (ETH on chain 324/312) and the seven non-EVM assets are gated.
    Every other asset/chain, including all live networks, returns None.
    """
    symbol = str(asset or "").strip().upper()
    if symbol == "ETH":
        try:
            env = _ZKSYNC_CHAIN_ENV.get(int(chain_id)) if chain_id is not None else None
        except (TypeError, ValueError):
            env = None
        return ("zksync", env) if env else None
    key = _ASSET_TO_KEY.get(symbol)
    if not key:
        return None
    if testnet_mode is None:
        testnet_mode = bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
    return key, ("testnet" if testnet_mode else "mainnet")


def _slot(network: str, environment: str) -> str:
    return f"{spec_for(network).key}:{check_environment(environment)}"


# ---------------------------------------------------------------- state storage

def _empty_state() -> dict[str, Any]:
    return {"rev": 0, "networks": {}}


def _parse_state(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        if not isinstance(data, dict) or not isinstance(data.get("networks", {}), dict):
            raise ValueError
        data.setdefault("networks", {})
        data["rev"] = int(data.get("rev") or 0)
        return data
    except Exception:
        # Unreadable state means every network is locked.
        return _empty_state()


def cached_state() -> dict[str, Any]:
    return _parse_state(getattr(get_settings(), SETTING_KEY, "{}"))


def _entry(state: dict[str, Any], slot: str) -> dict[str, Any]:
    entry = state.get("networks", {}).get(slot)
    return entry if isinstance(entry, dict) else {}


def is_unlocked(state: dict[str, Any], network: str, environment: str) -> bool:
    return _entry(state, _slot(network, environment)).get("locked") is False


async def _read_state_row(conn: Any, *, lock: str) -> dict[str, Any]:
    """Read the encrypted state inside the caller's transaction.

    lock='update' serialises unlock/relock/config writes; lock='share' lets purchase
    guards run concurrently with each other but not with a writer.
    """
    from . import secure_config

    suffix = "FOR UPDATE" if lock == "update" else "FOR SHARE"
    row = await conn.fetchrow(
        f"SELECT encrypted_value FROM noyra_runtime_config WHERE setting_key=$1 {suffix}", SETTING_KEY
    )
    if not row:
        return _empty_state()
    try:
        return _parse_state(secure_config._decrypt(secure_config._cipher(), SETTING_KEY, str(row["encrypted_value"])))
    except Exception:
        logger.error("[GAS READINESS] Encrypted readiness state could not be authenticated; treating all networks as locked.")
        return _empty_state()


async def _write_state_row(conn: Any, state: dict[str, Any]) -> None:
    from . import secure_config

    state["rev"] = int(state.get("rev") or 0) + 1
    encrypted = secure_config._encrypt(secure_config._cipher(), SETTING_KEY, json.dumps(state, separators=(",", ":")))
    await conn.execute(
        """INSERT INTO noyra_runtime_config(setting_key, encrypted_value, updated_at)
           VALUES($1,$2,NOW())
           ON CONFLICT(setting_key) DO UPDATE SET encrypted_value=EXCLUDED.encrypted_value, updated_at=NOW()""",
        SETTING_KEY, encrypted,
    )
    # Keep this process's cached Settings in step; other processes re-read the row.
    get_settings().__dict__[SETTING_KEY] = json.dumps(state, separators=(",", ":"))


async def _ensure_row(conn: Any) -> None:
    from . import secure_config

    await conn.execute(secure_config._TABLE_SQL)
    await conn.execute(
        "INSERT INTO noyra_runtime_config(setting_key, encrypted_value) VALUES($1,$2) ON CONFLICT(setting_key) DO NOTHING",
        SETTING_KEY, secure_config._encrypt(secure_config._cipher(), SETTING_KEY, json.dumps(_empty_state())),
    )


async def _audit(conn: Any, network: str, environment: str, action: str, actor: Any, outcome: str, detail: dict[str, Any]) -> None:
    await conn.execute(
        """INSERT INTO gas_network_readiness_audit(network_key,environment,action,actor_id,outcome,detail)
           VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
        network, environment, action, int(actor) if actor is not None else None, outcome, json.dumps(detail),
    )


def _pool():
    from .db import pool

    return pool()


async def load_state() -> dict[str, Any]:
    async with _pool().acquire() as conn:
        async with conn.transaction():
            return await _read_state_row(conn, lock="share")


# ---------------------------------------------------------------- chain probes

class ChainProbe(Protocol):
    """Read-only chain access. Deliberately has no sign or broadcast method."""

    def derived_address(self, environment: str) -> str: ...
    async def chain_identity(self, environment: str) -> int | str: ...
    async def native_balance(self, environment: str) -> Decimal: ...
    async def representative_fee(self, environment: str, transfer_native: Decimal) -> Decimal: ...
    async def verify_testnet_transaction(self, tx_hash: str, sender: str) -> dict[str, Any]: ...


def get_probe(network: str) -> ChainProbe | None:
    """Only networks with a complete adapter have a probe. Others stay un-unlockable."""
    if spec_for(network).adapter_blocker:
        return None
    if network == "zksync":
        return ZkSyncProbe()
    if network == "sui":
        return SuiProbe()
    if network == "aptos":
        return AptosProbe()
    if network == "near":
        return NearProbe()
    return None


class NearProbe:
    """Read-only NEAR probe; it shares the production adapter's RPC and fee rules."""

    def derived_address(self, environment: str) -> str:
        from .gas_near import _near_wallet
        return _near_wallet(environment)[0]

    async def chain_identity(self, environment: str) -> str:
        from .gas_near import near_native_gas_adapter
        return await near_native_gas_adapter._identity(check_environment(environment))

    async def native_balance(self, environment: str) -> Decimal:
        from .gas_near import YOCTO_PER_NEAR, near_native_gas_adapter
        account_id = self.derived_address(environment)
        amount = await near_native_gas_adapter._balance(account_id, check_environment(environment))
        return Decimal(amount) / Decimal(YOCTO_PER_NEAR)

    async def representative_fee(self, environment: str, transfer_native: Decimal) -> Decimal:
        from .gas_near import YOCTO_PER_NEAR, near_native_gas_adapter
        account_id, public_key, _ = near_native_gas_adapter._wallet(environment)
        await near_native_gas_adapter._signing_context(account_id, public_key, check_environment(environment))
        protocol_fee, _ = await near_native_gas_adapter._fee_quote(
            "noyra-readiness.near", check_environment(environment)
        )
        buffered = (int(protocol_fee) * 120 + 99) // 100
        return Decimal(buffered) / Decimal(YOCTO_PER_NEAR)

    async def verify_testnet_transaction(self, tx_hash: str, sender: str) -> dict[str, Any]:
        from .gas_near import _near_actual_fee, _near_result_failure, near_native_gas_adapter
        # Mainnet readiness must re-verify the recorded Testnet purchase using
        # the Testnet signer, never the Mainnet account supplied by evaluate().
        testnet_signer = self.derived_address("testnet")
        result = await near_native_gas_adapter._final_status(tx_hash, testnet_signer, "testnet")
        transaction = result.get("transaction") or {}
        price_result = await near_native_gas_adapter._rpc("gas_price", [None], environment="testnet")
        gas_price = int(price_result.get("gas_price") or 0)
        burned, _ = _near_actual_fee(result, gas_price)
        actions = transaction.get("actions") or []
        transfer = actions[0].get("Transfer") if len(actions) == 1 and isinstance(actions[0], dict) else None
        return {
            "success": not _near_result_failure(result)
                and str(result.get("final_execution_status") or "").upper() == "FINAL",
            "finality_verified": str(result.get("final_execution_status") or "").upper() == "FINAL",
            "hash": str(transaction.get("hash") or tx_hash),
            "sender": str(transaction.get("signer_id") or ""),
            "receiver": str(transaction.get("receiver_id") or ""),
            "amount_native": Decimal(int((transfer or {}).get("deposit") or 0)) / Decimal(10**24),
            "confirmations": 0,
            "fee_native": Decimal(burned) / Decimal(10**24),
        }


class ZkSyncProbe:
    def _cfg(self, environment: str) -> dict[str, Any]:
        from . import gas_networks

        network = gas_networks._network_config("ETH", NETWORKS["zksync"].chain_ids[check_environment(environment)])
        if not network or network.get("fee_model") != "zksync":
            raise ReadinessError("The zkSync Era registry entry is missing.")
        return network

    def derived_address(self, environment: str) -> str:
        from . import gas_networks

        return gas_networks._hot_account(self._cfg(environment)).address

    async def _w3(self, environment: str):
        from . import gas_networks

        env = check_environment(environment)
        chain_id = NETWORKS["zksync"].chain_ids[env]
        w3, _ = await gas_networks.evm_native_gas_adapter._web3("ETH", chain_id, readiness_check=True)
        return w3

    async def chain_identity(self, environment: str) -> int:
        import asyncio

        w3 = await self._w3(environment)
        return int(await asyncio.to_thread(lambda: w3.eth.chain_id))

    async def native_balance(self, environment: str) -> Decimal:
        import asyncio
        from . import gas_networks

        w3 = await self._w3(environment)
        wei = int(await asyncio.to_thread(w3.eth.get_balance, self.derived_address(environment)))
        return Decimal(wei) / gas_networks.WEI_PER_NATIVE

    async def representative_fee(self, environment: str, transfer_native: Decimal) -> Decimal:
        from . import gas_networks

        w3 = await self._w3(environment)
        chain_id = NETWORKS["zksync"].chain_ids[environment]
        fee = await gas_networks._zksync_fee_quote(
            w3, self.derived_address(environment), gas_networks._ZKSYNC_BURN_ESTIMATE_TARGET,
            int(transfer_native * gas_networks.WEI_PER_NATIVE), chain_id,
        )
        gas_limit, max_fee = gas_networks._zksync_quote_limits(fee)
        return Decimal(gas_limit * max_fee) / gas_networks.WEI_PER_NATIVE

    async def verify_testnet_transaction(self, tx_hash: str, sender: str) -> dict[str, Any]:
        import asyncio
        from web3 import Web3
        from . import gas_networks

        w3 = await self._w3("testnet")
        receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, tx_hash)
        transaction = await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
        latest = int(await asyncio.to_thread(lambda: w3.eth.block_number))
        gas_used = int(receipt.get("gasUsed", 0))
        price = int(receipt.get("effectiveGasPrice", 0))
        block_number = int(receipt.get("blockNumber", latest))
        tx_chain_id = int(transaction.get("chainId", 0))
        receiver = transaction.get("to")
        return {
            "success": int(receipt.get("status", 0)) == 1
                and tx_chain_id == NETWORKS["zksync"].chain_ids["testnet"]
                and receiver is not None,
            "hash": Web3.to_hex(receipt.get("transactionHash")).lower(),
            "sender": Web3.to_checksum_address(receipt.get("from")),
            "receiver": Web3.to_checksum_address(receiver) if receiver else "",
            "amount_native": Decimal(int(transaction.get("value", 0))) / gas_networks.WEI_PER_NATIVE,
            "chain_id": tx_chain_id,
            "confirmations": max(0, latest - block_number + 1),
            "fee_native": Decimal(gas_used * price) / gas_networks.WEI_PER_NATIVE,
        }


class SuiProbe:
    """Read-only Sui access (GraphQL reads and simulation). No sign or broadcast method."""

    def _adapter(self):
        from .gas_sui import sui_native_gas_adapter

        return sui_native_gas_adapter

    def derived_address(self, environment: str) -> str:
        return self._adapter().derived_address(check_environment(environment))

    async def chain_identity(self, environment: str) -> int:
        return await self._adapter().chain_identity(check_environment(environment))

    async def native_balance(self, environment: str) -> Decimal:
        from .gas_sui import MIST

        env = check_environment(environment)
        adapter = self._adapter()
        return Decimal(await adapter.native_balance_mist(adapter.derived_address(env), env)) / MIST

    async def representative_fee(self, environment: str, transfer_native: Decimal) -> Decimal:
        env = check_environment(environment)
        adapter = self._adapter()
        return await adapter.representative_fee_native(adapter.derived_address(env), transfer_native, env)

    async def verify_testnet_transaction(self, tx_hash: str, sender: str) -> dict[str, Any]:
        from .gas_sui import MIST, net_fee_mist

        adapter = self._adapter()
        tx = await adapter.fetch_transaction(tx_hash, "testnet")
        if not tx or not isinstance(tx.get("effects"), dict):
            raise ReadinessError("The Sui testnet transaction was not found.")
        effects = tx["effects"]
        checkpoint = (effects.get("checkpoint") or {}).get("sequenceNumber")
        latest = (await adapter._graphql("{ checkpoint { sequenceNumber } }", environment="testnet")).get("checkpoint") or {}
        depth = max(0, int(latest.get("sequenceNumber", 0)) - int(checkpoint)) if checkpoint is not None else 0
        return {
            "success": str(effects.get("status")) == "SUCCESS" and checkpoint is not None,
            "hash": str(tx.get("digest") or ""),
            "sender": str((tx.get("sender") or {}).get("address") or ""),
            "confirmations": depth,
            "fee_native": Decimal(net_fee_mist(((effects.get("gasEffects") or {}).get("gasSummary")) or {})) / MIST,
        }


class AptosProbe:
    """Read-only Aptos access (REST reads and simulation). No sign or submit method."""

    def _adapter(self):
        from .gas_aptos import aptos_native_gas_adapter

        return aptos_native_gas_adapter

    def derived_address(self, environment: str) -> str:
        return self._adapter().derived_address(check_environment(environment))

    async def chain_identity(self, environment: str) -> int:
        return await self._adapter().chain_identity(check_environment(environment))

    async def native_balance(self, environment: str) -> Decimal:
        from .gas_aptos import OCTA

        env = check_environment(environment)
        adapter = self._adapter()
        return Decimal(await adapter.native_balance_octas(adapter.derived_address(env), env)) / OCTA

    async def representative_fee(self, environment: str, transfer_native: Decimal) -> Decimal:
        env = check_environment(environment)
        adapter = self._adapter()
        return await adapter.representative_fee_native(adapter.derived_address(env), transfer_native, env)

    async def verify_testnet_transaction(self, tx_hash: str, sender: str) -> dict[str, Any]:
        from .gas_aptos import OCTA, fee_octas

        adapter = self._adapter()
        tx, meta = await adapter.fetch_transaction(tx_hash, "testnet")
        if not tx or str(tx.get("type")) != "user_transaction":
            raise ReadinessError("The Aptos testnet transaction was not found or is still pending.")
        status, block, _ = await adapter._request("GET", f"/blocks/by_version/{int(tx['version'])}", environment="testnet")
        info = await adapter.ledger_info("testnet")
        depth = 0
        if status == 200 and isinstance(block, dict) and "block_height" in block:
            depth = max(0, int(info.get("block_height", 0)) - int(block["block_height"]))
        return {
            "success": tx.get("success") is True and str(tx.get("vm_status")) == "Executed successfully",
            "hash": str(tx.get("hash") or ""),
            "sender": str(tx.get("sender") or ""),
            "confirmations": depth,
            "fee_native": Decimal(fee_octas(int(tx["gas_used"]), int(tx["gas_unit_price"]))) / OCTA,
        }


# ---------------------------------------------------------------- readiness report

@dataclass
class ReadinessReport:
    network: str
    environment: str
    locked: bool
    ready: bool
    address: str = ""
    balance: Decimal | None = None
    required_reserve: Decimal | None = None
    validation_status: str = "missing"
    blocker: str = ""
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.locked:
            return "LOCKED" if not self.ready else "LOCKED (ready)"
        return "UNLOCKED" if self.ready else "UNLOCKED (not ready)"


def _decimal(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def _config(entry: dict[str, Any]) -> tuple[Decimal | None, Decimal | None, str]:
    cfg = entry.get("config") or {}
    return _decimal(cfg.get("min_reserve")), _decimal(cfg.get("representative_transfer")), str(cfg.get("expected_address") or "")


async def _load_completed_testnet_purchase(tx_hash: str) -> dict[str, Any] | None:
    row = await _pool().fetchrow(
        """SELECT id,status,test_only,asset,destination_address,native_amount,tx_hash,
                  actual_network_fee_native,wallet_address,chain_id,
                  (encrypted_signed_tx IS NOT NULL) AS signed_persisted
           FROM gas_purchase_quotes WHERE tx_hash=$1 OR (tx_hash LIKE '0x%' AND lower(tx_hash)=lower($1))""",
        tx_hash,
    )
    return dict(row) if row else None


async def evaluate(network: str, environment: str, *, state: dict[str, Any] | None = None,
                   probe: ChainProbe | None = None, check_chain: bool = True) -> ReadinessReport:
    """Read-only, fail-closed evaluation. Never raises for a failed check and never sends anything."""
    spec = spec_for(network)
    env = check_environment(environment)
    state = state if state is not None else await load_state()
    entry = _entry(state, _slot(spec.key, env))
    report = ReadinessReport(spec.key, env, locked=entry.get("locked") is not False, ready=False)
    report.validation_status = "not applicable" if spec.adapter_blocker else "missing"

    def fail(name: str, detail: str) -> ReadinessReport:
        report.checks.append((name, False, detail))
        report.blocker = report.blocker or detail
        return report

    def ok(name: str, detail: str = "ok") -> None:
        report.checks.append((name, True, detail))

    if spec.adapter_blocker:
        return fail("adapter", spec.adapter_blocker)
    ok("adapter")
    probe = probe or get_probe(spec.key)
    if probe is None:
        return fail("adapter", "No chain probe is available.")

    reserve, transfer, expected = _config(entry)
    if reserve is None or transfer is None or not expected:
        return fail("config", "Set a minimum reserve, a representative transfer amount and the expected wallet address first.")
    ok("config")
    report.required_reserve = reserve + transfer

    try:
        address = probe.derived_address(env)
    except Exception as exc:
        return fail("wallet", f"The {env} wallet is not configured or cannot be decrypted. {type(exc).__name__}")
    report.address = address
    if address.lower() != expected.lower():
        return fail("wallet", "The wallet derived from the stored key does not match the expected address.")
    ok("wallet")

    if not check_chain:
        return fail("chain", "Chain checks were skipped.")
    try:
        identity = await probe.chain_identity(env)
    except Exception as exc:
        return fail("rpc", f"No healthy {spec.name} {env} RPC. {type(exc).__name__}")
    ok("rpc")
    expected_identity = spec.chain_ids[env]
    identity_matches = (
        str(identity) == str(expected_identity)
        if isinstance(expected_identity, str)
        else expected_identity is not None and int(identity) == int(expected_identity)
    )
    if not identity_matches:
        return fail("identity", f"RPC reports chain {identity}; expected {expected_identity} for {spec.name} {env}.")
    ok("identity")

    try:
        balance = await probe.native_balance(env)
        fee = await probe.representative_fee(env, transfer)
    except Exception as exc:
        return fail("balance", f"Could not read the native balance or fee. {type(exc).__name__}")
    report.balance = balance
    report.required_reserve = reserve + transfer + fee
    if balance < report.required_reserve:
        return fail("balance", f"Balance {balance} {spec.asset} is below the required reserve {report.required_reserve} {spec.asset}.")
    ok("balance")

    # Mainnet evidence is the testnet record of the same network plus this read-only pass.
    evidence_entry = entry if env == "testnet" else _entry(state, _slot(spec.key, "testnet"))
    tx_hash = str((evidence_entry.get("validation") or {}).get("tx_hash") or "")
    if not tx_hash:
        report.validation_status = "missing"
        return fail("validation", "No testnet end-to-end validation purchase is recorded." if env == "testnet"
                    else "Mainnet needs a recorded and re-verifiable testnet validation purchase first.")
    try:
        purchase = await _load_completed_testnet_purchase(tx_hash)
        verified = await probe.verify_testnet_transaction(tx_hash, expected if env == "testnet" else "")
        testnet_address = address if env == "testnet" else probe.derived_address("testnet")
        problems = _evidence_problems(purchase, verified, testnet_address, tx_hash)
    except Exception as exc:
        report.validation_status = "unverifiable"
        return fail("validation", f"The validation transaction could not be re-verified. {type(exc).__name__}")
    if problems:
        report.validation_status = "failed"
        return fail("validation", problems)
    report.validation_status = "verified"
    ok("validation")
    report.ready = True
    return report


def _evidence_problems(purchase: dict[str, Any] | None, chain: dict[str, Any], wallet: str, expected_tx_hash: str = "") -> str:
    """Sign, broadcast, receipt/finality, fee accounting and reconciliation must all be proven."""
    if not purchase:
        return "No completed Noyra testnet purchase matches the validation transaction (reconciliation not proven)."
    got = str(chain.get("hash") or "")
    if expected_tx_hash and (got.lower() != expected_tx_hash.lower()
                             or (not expected_tx_hash.startswith("0x") and got != expected_tx_hash)):
        return "The on-chain receipt hash does not match the recorded validation transaction."
    if not purchase.get("test_only") or str(purchase.get("status")) != "completed":
        return "The validation purchase is not a completed testnet purchase."
    if not purchase.get("signed_persisted"):
        return "The validation purchase has no persisted signed transaction (sign/recovery not proven)."
    if not chain.get("success"):
        return "The validation transaction did not succeed on-chain."
    if str(chain.get("sender", "")).lower() != wallet.lower():
        return "The validation transaction was not sent by the configured testnet Gas wallet."
    if str(purchase.get("asset") or "").upper() == "NEAR":
        if not chain.get("finality_verified"):
            return "The NEAR validation transaction has not reached protocol FINAL execution."
        if str(chain.get("receiver") or "").lower() != str(purchase.get("destination_address") or "").lower():
            return "The NEAR validation transaction receiver does not match the completed purchase."
        if Decimal(str(chain.get("amount_native") or 0)) != Decimal(str(purchase.get("native_amount") or 0)):
            return "The NEAR validation transaction amount does not match the completed purchase."
    elif int(purchase.get("chain_id") or 0) == NETWORKS["zksync"].chain_ids["testnet"]:
        if int(chain.get("chain_id") or 0) != NETWORKS["zksync"].chain_ids["testnet"]:
            return "The zkSync validation transaction belongs to the wrong chain."
        if str(chain.get("receiver") or "").lower() != str(purchase.get("destination_address") or "").lower():
            return "The zkSync validation transaction receiver does not match the completed purchase."
        if Decimal(str(chain.get("amount_native") or 0)) != Decimal(str(purchase.get("native_amount") or 0)):
            return "The zkSync validation transaction amount does not match the completed purchase."
        if int(chain.get("confirmations", 0)) < TESTNET_CONFIRMATIONS:
            return f"The validation transaction has fewer than {TESTNET_CONFIRMATIONS} confirmations."
    elif int(chain.get("confirmations", 0)) < TESTNET_CONFIRMATIONS:
        return f"The validation transaction has fewer than {TESTNET_CONFIRMATIONS} confirmations."
    recorded = purchase.get("actual_network_fee_native")
    if recorded is None or Decimal(str(recorded)) != Decimal(str(chain.get("fee_native"))):
        return "The recorded network fee does not equal the on-chain fee (fee accounting mismatch)."
    return ""


# ---------------------------------------------------------------- Super Admin actions

def unlock_phrase(network: str, environment: str) -> str:
    return f"UNLOCK {spec_for(network).key.upper()} {check_environment(environment).upper()}"


def relock_phrase(network: str, environment: str) -> str:
    return f"RELOCK {spec_for(network).key.upper()} {check_environment(environment).upper()}"


async def _mutate(network: str, environment: str, action: str, actor: Any, fn, *, expect_rev: int | None = None) -> dict[str, Any]:
    spec, env = spec_for(network), check_environment(environment)
    slot = f"{spec.key}:{env}"
    async with _pool().acquire() as conn:
        async with conn.transaction():
            await _ensure_row(conn)
            state = await _read_state_row(conn, lock="update")
            if expect_rev is not None and int(state.get("rev") or 0) != expect_rev:
                await _audit(conn, spec.key, env, action, actor, "refused", {"reason": "state changed concurrently"})
                raise ReadinessError("Readiness state changed while checks were running. Run the checks again.")
            entry = dict(_entry(state, slot))
            result = fn(entry)
            state["networks"][slot] = result
            await _write_state_row(conn, state)
            await _audit(conn, spec.key, env, action, actor, "ok", {k: result.get(k) for k in ("locked", "relock_reason")})
            return result


async def set_config(network: str, environment: str, actor: Any, *, min_reserve: Any,
                     representative_transfer: Any, expected_address: str) -> None:
    """Super Admin-only non-secret thresholds. Changing them re-locks the pair."""
    _require_super_admin(actor)
    reserve, transfer = _decimal(min_reserve), _decimal(representative_transfer)
    address = str(expected_address or "").strip()
    if reserve is None or transfer is None or not address or len(address) > 128 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", address):
        raise ReadinessError("Provide a positive reserve, a positive representative transfer and a valid wallet address.")

    def apply(entry: dict[str, Any]) -> dict[str, Any]:
        entry["config"] = {"min_reserve": str(reserve), "representative_transfer": str(transfer), "expected_address": address}
        entry["locked"] = True
        entry["relock_reason"] = "configuration changed"
        entry["relocked_at"] = _now()
        return entry

    await _mutate(network, environment, "set_config", actor, apply)


async def record_testnet_validation(network: str, actor: Any, tx_hash: str, *, probe: ChainProbe | None = None) -> None:
    """Record a completed Noyra testnet purchase as E2E evidence after re-verifying it. Testnet only."""
    _require_super_admin(actor)
    spec = spec_for(network)
    tx = str(tx_hash or "").strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{64}", tx):
        tx = tx.lower()  # EVM hashes are case-insensitive; base58 digests (Sui) are not
    elif not re.fullmatch(r"[A-Za-z0-9]{32,128}", tx):
        raise ReadinessError("Provide a valid transaction hash.")
    state = await load_state()
    report = await _evaluate_with_evidence(spec.key, tx, state, probe)
    if report:
        raise ReadinessError(report)

    def apply(entry: dict[str, Any]) -> dict[str, Any]:
        entry["validation"] = {"tx_hash": tx, "recorded_by": int(actor), "recorded_at": _now()}
        return entry

    await _mutate(spec.key, "testnet", "record_validation", actor, apply)


async def _evaluate_with_evidence(network: str, tx: str, state: dict[str, Any], probe: ChainProbe | None) -> str:
    probe = probe or get_probe(network)
    if probe is None:
        return spec_for(network).adapter_blocker or "No chain probe is available."
    entry = _entry(state, _slot(network, "testnet"))
    _, _, expected = _config(entry)
    if not expected:
        return "Configure the testnet pair first."
    try:
        purchase = await _load_completed_testnet_purchase(tx)
        chain = await probe.verify_testnet_transaction(tx, expected)
        return _evidence_problems(purchase, chain, probe.derived_address("testnet"), tx)
    except Exception as exc:
        return f"The transaction could not be verified. {type(exc).__name__}"


async def unlock(network: str, environment: str, actor: Any, *, confirm: str, probe: ChainProbe | None = None) -> ReadinessReport:
    """Unlock one network/environment. Super Admin only, explicit phrase, fresh checks, no broadcast."""
    actor_id = _require_super_admin(actor)
    spec, env = spec_for(network), check_environment(environment)
    if str(confirm or "") != unlock_phrase(spec.key, env):
        raise ReadinessError("Explicit confirmation is required to unlock.")
    state = await load_state()
    start_rev = int(state.get("rev") or 0)
    report = await evaluate(spec.key, env, state=state, probe=probe)
    if not report.ready:
        raise ReadinessError(f"{spec.name} {env} stays locked: {report.blocker}")

    def apply(entry: dict[str, Any]) -> dict[str, Any]:
        entry.update({"locked": False, "unlocked_by": actor_id, "unlocked_at": _now(), "relock_reason": ""})
        return entry

    # The row lock plus rev check make a stale evaluation unable to unlock after a concurrent change.
    await _mutate(spec.key, env, "unlock", actor_id, apply, expect_rev=start_rev)
    report.locked = False
    return report


async def relock(network: str, environment: str, actor: Any, *, confirm: str, reason: str = "Super Admin relock") -> None:
    actor_id = _require_super_admin(actor)
    spec, env = spec_for(network), check_environment(environment)
    if str(confirm or "") != relock_phrase(spec.key, env):
        raise ReadinessError("Explicit confirmation is required to relock.")
    await _force_lock(spec.key, env, actor_id, reason, action="relock")


async def set_manual_enabled(network: str, environment: str, actor: Any, enabled: bool) -> None:
    """Direct Super Admin ON/OFF for zkSync Mainnet, Aptos and NEAR.

    Skips readiness forms and Testnet evidence. Wallet, chain identity, balance,
    fee, signing, receipt and persisted-transaction checks remain in each adapter.
    """
    actor_id = _require_super_admin(actor)
    spec, env = spec_for(network), check_environment(environment)
    if not (spec.key == "zksync" and env == "mainnet") and spec.key not in {"aptos", "near"}:
        raise ReadinessError("Manual enable is available only for zkSync Mainnet, Aptos and NEAR.")
    enabled = bool(enabled)

    def apply(entry: dict[str, Any]) -> dict[str, Any]:
        entry["locked"] = not enabled
        if enabled:
            entry.update({"unlocked_by": actor_id, "unlocked_at": _now(),
                          "relock_reason": "", "manual_toggle": True})
        else:
            entry.update({"relocked_by": actor_id, "relocked_at": _now(),
                          "relock_reason": "disabled by Super Admin", "manual_toggle": True})
        return entry

    await _mutate(spec.key, env, "manual_enable" if enabled else "manual_disable", actor_id, apply)


async def _force_lock(network: str, environment: str, actor: Any, reason: str, *, action: str) -> None:
    def apply(entry: dict[str, Any]) -> dict[str, Any]:
        entry.update({"locked": True, "relocked_by": actor, "relocked_at": _now(), "relock_reason": str(reason)[:200]})
        return entry

    await _mutate(network, environment, action, actor, apply)


# ---------------------------------------------------------------- purchase-route guards

def _blocked_message(spec: NetworkSpec, env: str) -> str:
    return f"{spec.name} {env} native Gas is locked. No transaction was created."


async def guard(asset: str, chain_id: int | None, stage: str, *, telegram_id: int | None = None,
                conn: Any = None, has_broadcast: bool = False, testnet_mode: bool | None = None) -> None:
    """Server-side stage guard. No-op for every network outside the eight gated ones.

    Raises ReadinessError (fail closed) when the pair is locked. Reads state inside the
    caller's transaction with a shared row lock when a connection is given, so it
    serialises against unlock/relock.
    """
    if stage not in STAGES:
        raise ReadinessError("Unknown Gas stage.")
    target = classify(asset, chain_id, testnet_mode=testnet_mode)
    if target is None:
        return
    key, env = target
    spec = NETWORKS[key]
    if stage == "reconcile":
        return  # read-only status checks of an existing hash are always allowed
    if spec.adapter_blocker:
        # No adapter: nothing can legitimately be in flight, and nothing may start.
        raise ReadinessError(f"{spec.name} native Gas is not available: {spec.adapter_blocker}")
    if conn is not None:
        state = await _read_state_row(conn, lock="share")
    else:
        state = await load_state()
    entry = _entry(state, _slot(key, env))
    if is_unlocked(state, key, env):
        return
    if stage == "settlement" and has_broadcast:
        return  # an order whose transaction is already on-chain must still settle after a relock
    if (not entry.get("manual_toggle") and env == "testnet"
            and stage in {"quote", "confirm", "sign", "broadcast", "settlement"}
            and bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
            and telegram_id is not None and is_super_admin(telegram_id)):
        return  # legacy Super Admin Testnet validation path for networks not using direct toggles
    raise ReadinessError(_blocked_message(spec, env))


async def guard_chain_stage(asset: str, chain_id: int | None, stage: str) -> None:
    """Adapter-level guard (no actor known). Mainnet requires an unlocked pair; testnet may
    pass while locked only in testnet-only mode (the service layer limits that to Super Admins)."""
    target = classify(asset, chain_id)
    if target is None:
        return
    key, env = target
    spec = NETWORKS[key]
    if spec.adapter_blocker:
        raise ReadinessError(f"{spec.name} native Gas is not available: {spec.adapter_blocker}")
    state = await load_state()
    entry = _entry(state, _slot(key, env))
    if is_unlocked(state, key, env):
        return
    if (not entry.get("manual_toggle") and env == "testnet"
            and bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)):
        return
    raise ReadinessError(_blocked_message(spec, env))


async def enforce_reserve(asset: str, chain_id: int | None, *, balance: Decimal, amount: Decimal, fee: Decimal) -> None:
    """Re-check the live balance immediately before quoting or signing.

    If balance - amount - fee would drop below the configured operating reserve, relock
    the pair (new quotes and purchases stop) and refuse. Already-persisted transactions are
    unaffected: they reconcile by hash and are never rebroadcast with a different payload.
    """
    target = classify(asset, chain_id)
    if target is None:
        return
    key, env = target
    state = await load_state()
    entry = _entry(state, _slot(key, env))
    reserve, transfer, _ = _config(entry)
    if entry.get("manual_toggle"):
        reserve = Decimal(0)
    needed = (reserve or Decimal(0)) + Decimal(amount) + Decimal(fee)
    if reserve is None or Decimal(balance) < needed:
        if is_unlocked(state, key, env):
            try:
                await _force_lock(key, env, None, "balance below required reserve", action="auto_relock")
            except Exception:
                logger.error("[GAS READINESS] Automatic relock failed for %s %s.", key, env, exc_info=True)
        raise ReadinessError(
            f"{NETWORKS[key].name} {env} treasury is below the required reserve. New Gas orders are paused."
        )
