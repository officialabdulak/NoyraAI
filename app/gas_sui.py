"""Native SUI transfer adapter (Sui Testnet; Mainnet signing/broadcast is refused).

Sui's public JSON-RPC was retired, so all chain access goes through the public
GraphQL endpoints (read, simulate, execute).  Transactions are BCS-encoded with
the maintained ``pysui`` SDK's BCS types, signed locally with the encrypted
Ed25519 hot-wallet seed, persisted (encrypted) before broadcast, and reconciled
by digest.  Nothing here runs unless the server-side readiness guards and the
purchase route allow it.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

import httpx
from cryptography.fernet import Fernet, InvalidToken
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature

from .config import get_settings
from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult
from . import gas_readiness
from .gas_wallets import _base58_decode, _base58_encode, _hex_seed, validate_non_evm_wallet

MIST = Decimal(1_000_000_000)
SUI_COIN_TYPE = "0x2::sui::SUI"
SUI_COIN_OBJECT_TYPE = "0x2::coin::Coin<0x2::sui::SUI>"

# First four bytes of each network's genesis checkpoint digest (Sui "chain id").
SUI_MAINNET_CHAIN_ID = 0x35834A8A
SUI_TESTNET_CHAIN_ID = 0x4C78ADAC
SUI_CHAIN_IDS = {"mainnet": SUI_MAINNET_CHAIN_ID, "testnet": SUI_TESTNET_CHAIN_ID}
SUI_GENESIS_DIGESTS = {
    "mainnet": "4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S",
    "testnet": "69WiPg3DAQiwdxfncX6wYQ2siKwAe6L9BZthQea3JNMD",
}
SUI_GRAPHQL_URLS = {
    "mainnet": "https://graphql.mainnet.sui.io/graphql",
    "testnet": "https://graphql.testnet.sui.io/graphql",
}
SUI_EXPLORERS = {"mainnet": "https://suiscan.xyz/mainnet", "testnet": "https://suiscan.xyz/testnet"}
SUI_NAMES = {"mainnet": "Sui Mainnet", "testnet": "Sui Testnet"}

# Hard invariant for this release: this adapter never signs or broadcasts on Mainnet.
# Flipping it requires a separate, reviewed change after a real testnet E2E run.
MAINNET_BROADCAST_PERMITTED = False

# Provisional budget used only to simulate; the quoted budget is derived from the result.
SIMULATION_BUDGET = 50_000_000
MIN_BUDGET = 2_000_000
BUDGET_BUFFER = Decimal("1.20")
MAX_GAS_PAYMENT_OBJECTS = 250
MAX_COIN_PAGES = 20
_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class CoinRef:
    object_id: str
    version: int
    digest: str
    balance: int


def select_gas_coins(coins: list[CoinRef], required: int) -> list[CoinRef]:
    """Pick the largest coins first until they cover ``required`` MIST.

    All selected coins become the gas payment (the protocol smashes them into the
    first one), so no separate merge command or extra signing step is needed.
    """
    if required <= 0:
        raise GasNetworkError("The required SUI amount is invalid.")
    chosen: list[CoinRef] = []
    total = 0
    for coin in sorted((c for c in coins if c.balance > 0), key=lambda c: (-c.balance, c.object_id)):
        chosen.append(coin)
        total += coin.balance
        if total >= required:
            return chosen
        if len(chosen) >= MAX_GAS_PAYMENT_OBJECTS:
            break
    raise GasNetworkError("The SUI Gas hot wallet does not have enough SUI coins for this transfer and its network-fee reserve.")


def _bcs():
    from pysui.sui.sui_bcs import bcs  # heavy import; only when a transaction is built

    return bcs


def build_transfer_bytes(
    sender: str, destination: str, amount_mist: int, coins: list[CoinRef], gas_price: int, budget: int,
) -> bytes:
    """BCS TransactionData: SplitCoins(GasCoin, [amount]) then TransferObjects([split], destination)."""
    bcs = _bcs()
    if amount_mist <= 0 or budget <= 0 or gas_price <= 0 or not coins:
        raise GasNetworkError("The SUI transfer parameters are invalid.")
    inputs = [
        bcs.CallArg("Pure", list(int(amount_mist).to_bytes(8, "little"))),
        bcs.CallArg("Pure", list(bytes.fromhex(destination[2:]))),
    ]
    commands = [
        bcs.Command("SplitCoin", bcs.SplitCoin(bcs.Argument("GasCoin", None), [bcs.Argument("Input", 0)])),
        bcs.Command("TransferObjects", bcs.TransferObjects([bcs.Argument("Result", 0)], bcs.Argument("Input", 1))),
    ]
    payment = [
        bcs.ObjectReference(bcs.Address.from_str(c.object_id), int(c.version), bcs.Digest.from_str(c.digest))
        for c in coins
    ]
    data = bcs.TransactionData("V1", bcs.TransactionDataV1(
        bcs.TransactionKind("ProgrammableTransaction", bcs.ProgrammableTransaction(inputs, commands)),
        bcs.Address.from_str(sender),
        bcs.GasData(payment, bcs.Address.from_str(sender), int(gas_price), int(budget)),
        bcs.TransactionExpiration("None", None),
    ))
    return bytes(data.serialize())


def transaction_digest(tx_bytes: bytes) -> str:
    return _base58_encode(hashlib.blake2b(b"TransactionData::" + tx_bytes, digest_size=32).digest())


def _intent_digest(tx_bytes: bytes) -> bytes:
    return hashlib.blake2b(b"\x00\x00\x00" + tx_bytes, digest_size=32).digest()


def sign_transaction(seed_hex: str, tx_bytes: bytes) -> str:
    """Base64 Sui serialized signature: flag(0x00 Ed25519) || signature || public key."""
    pair = Keypair.from_seed(_hex_seed(seed_hex))
    signature = bytes(pair.sign_message(_intent_digest(tx_bytes)))
    return base64.b64encode(b"\x00" + signature + bytes(pair.pubkey())).decode()


def verify_signature(signature_b64: str, tx_bytes: bytes) -> str:
    """Verify an Ed25519 Sui signature over tx_bytes and return the signer's Sui address."""
    raw = base64.b64decode(signature_b64, validate=True)
    if len(raw) != 97 or raw[0] != 0:
        raise ValueError("unsupported signature scheme")
    signature, public_key = Signature.from_bytes(raw[1:65]), raw[65:]
    if not signature.verify(Pubkey.from_bytes(public_key), _intent_digest(tx_bytes)):
        raise ValueError("signature does not verify")
    return "0x" + hashlib.blake2b(b"\x00" + public_key, digest_size=32).hexdigest()


def decode_transfer(tx_bytes: bytes) -> dict[str, Any]:
    """Decode a transaction we built and return its sender, recipient, amount and gas data.

    Raises ValueError for anything that is not exactly the single-transfer shape.
    """
    bcs = _bcs()
    try:
        data = bcs.TransactionData.deserialize(tx_bytes)
    except Exception as exc:
        raise ValueError("undecodable transaction") from exc
    v1 = data.value
    kind = v1.TransactionKind
    if kind.enum_name != "ProgrammableTransaction":
        raise ValueError("unexpected transaction kind")
    pt = kind.value
    if len(pt.Inputs) != 2 or len(pt.Command) != 2:
        raise ValueError("unexpected transaction shape")
    amount_in, recipient_in = pt.Inputs
    if amount_in.enum_name != "Pure" or recipient_in.enum_name != "Pure":
        raise ValueError("unexpected inputs")
    amount_bytes, recipient_bytes = bytes(amount_in.value), bytes(recipient_in.value)
    if len(amount_bytes) != 8 or len(recipient_bytes) != 32:
        raise ValueError("unexpected input sizes")
    split, transfer = pt.Command
    if split.enum_name != "SplitCoin" or transfer.enum_name != "TransferObjects":
        raise ValueError("unexpected commands")
    if split.value.FromCoin.enum_name != "GasCoin" or len(split.value.Amount) != 1:
        raise ValueError("unexpected split")
    if (split.value.Amount[0].enum_name, split.value.Amount[0].value) != ("Input", 0):
        raise ValueError("unexpected split amount")
    if (len(transfer.value.Objects) != 1 or transfer.value.Objects[0].enum_name != "Result"
            or transfer.value.Objects[0].value != 0
            or (transfer.value.Address.enum_name, transfer.value.Address.value) != ("Input", 1)):
        raise ValueError("unexpected transfer")
    if v1.TransactionExpiration.enum_name != "None":
        raise ValueError("unexpected expiration")
    gas = v1.GasData
    if gas.Owner.to_address_str() != v1.Sender.to_address_str():
        raise ValueError("gas owner is not the sender")
    return {
        "sender": v1.Sender.to_address_str(),
        "recipient": "0x" + recipient_bytes.hex(),
        "amount_mist": int.from_bytes(amount_bytes, "little"),
        "gas_price": int(gas.Price),
        "budget": int(gas.Budget),
        "gas_objects": [r.ObjectID.to_address_str() for r in gas.Payment],
    }


def net_fee_mist(summary: dict[str, Any]) -> int:
    """Total fee charged: computation + storage - storage rebate (never below zero)."""
    try:
        computation = int(summary["computationCost"])
        storage = int(summary["storageCost"])
        rebate = int(summary["storageRebate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GasNetworkError("Sui returned an incomplete gas summary.", manual_review=True) from exc
    return max(0, computation + storage - rebate)


def normalize_address(value: str) -> str:
    text = str(value or "").strip()
    if not _ADDRESS_RE.fullmatch(text):
        raise GasNetworkError("Enter a valid Sui address (0x followed by 64 hexadecimal characters).")
    return text.lower()


_EFFECTS = """effects{digest status executionError{message} checkpoint{sequenceNumber}
  gasEffects{gasSummary{computationCost storageCost storageRebate nonRefundableStorageFee}}
  balanceChanges{nodes{owner{address} coinType{repr} amount}}}"""


class SuiNativeGasAdapter:
    """Native SUI adapter: local signing, simulation-based fees, digest reconciliation."""

    # -- environment -------------------------------------------------------------------
    def _environment(self) -> str:
        return "testnet" if bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY) else "mainnet"

    def _network(self, environment: str | None = None) -> dict[str, Any]:
        env = environment or self._environment()
        return {
            "environment": env, "network": SUI_NAMES[env], "chain_id": SUI_CHAIN_IDS[env],
            "graphql_url": SUI_GRAPHQL_URLS[env], "explorer": SUI_EXPLORERS[env], "testnet": env == "testnet",
        }

    def validate_destination(self, destination: str) -> str:
        return normalize_address(destination)

    # -- wallet ------------------------------------------------------------------------
    def _private_key(self, environment: str | None = None) -> str:
        env = environment or self._environment()
        try:
            wallets = json.loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
        except (TypeError, ValueError) as exc:
            raise GasNetworkError("The encrypted non-EVM wallet settings are invalid.") from exc
        if not isinstance(wallets, dict):
            raise GasNetworkError("The encrypted non-EVM wallet settings are invalid.")
        key = str(wallets.get(f"sui:{env}") or "").strip()
        if not key or key == "0":
            raise GasNetworkError("The Sui Gas hot wallet is not configured for this network.")
        try:
            validate_non_evm_wallet("sui", key)
        except Exception:
            raise GasNetworkError("The configured Sui Gas hot-wallet key is invalid.") from None
        return key.removeprefix("0x").lower()

    def derived_address(self, environment: str | None = None) -> str:
        return validate_non_evm_wallet("sui", self._private_key(environment))

    def validate_private_key(self, value: str) -> str:
        try:
            return validate_non_evm_wallet("sui", value)
        except Exception as exc:
            raise GasNetworkError("Send a valid 32-byte Sui Ed25519 seed (64 hex characters).") from exc

    def _fernet(self) -> Fernet:
        key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
        if not key:
            raise GasNetworkError("The wallet encryption key is not configured.")
        try:
            return Fernet(key.encode())
        except Exception as exc:
            raise GasNetworkError("The wallet encryption key is invalid.") from exc

    # -- chain access (GraphQL) --------------------------------------------------------
    async def _graphql(self, query: str, variables: dict[str, Any] | None = None, *, environment: str | None = None) -> dict[str, Any]:
        url = self._network(environment)["graphql_url"]
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=7.0)) as client:
                response = await client.post(url, json={"query": query, "variables": variables or {}})
                response.raise_for_status()
                body = response.json()
        except Exception as exc:
            raise GasNetworkError("Could not reach the selected Sui endpoint.") from exc
        if not isinstance(body, dict) or body.get("errors") or not isinstance(body.get("data"), dict):
            raise GasNetworkError("The Sui endpoint returned an error response.")
        return body["data"]

    async def chain_identity(self, environment: str | None = None) -> int:
        env = environment or self._environment()
        data = await self._graphql("{ chainIdentifier }", environment=env)
        digest = str(data.get("chainIdentifier") or "")
        try:
            raw = _base58_decode(digest)
        except Exception as exc:
            raise GasNetworkError("Sui returned an invalid chain identifier.") from exc
        if len(raw) != 32:
            raise GasNetworkError("Sui returned an invalid chain identifier.")
        return int.from_bytes(raw[:4], "big")

    async def _require_identity(self, environment: str) -> None:
        identity = await self.chain_identity(environment)
        if identity != SUI_CHAIN_IDS[environment]:
            raise GasNetworkError(
                f"The Sui endpoint reports chain {identity:08x}, expected {SUI_CHAIN_IDS[environment]:08x} "
                f"for {SUI_NAMES[environment]}."
            )

    async def native_balance_mist(self, address: str, environment: str | None = None) -> int:
        """Spendable SUI held in coin objects (conservative: excludes address-balance accumulators)."""
        data = await self._graphql(
            "query($a:SuiAddress!){address(address:$a){balance(coinType:\"%s\"){coinBalance}}}" % SUI_COIN_TYPE,
            {"a": address}, environment=environment,
        )
        balance = ((data.get("address") or {}).get("balance") or {}).get("coinBalance")
        if balance is None:
            return 0
        return int(balance)

    async def _coins(self, address: str, environment: str) -> list[CoinRef]:
        coins: list[CoinRef] = []
        cursor = None
        query = ("query($a:SuiAddress!,$c:String){address(address:$a){objects(first:50,after:$c,filter:{type:\"%s\"})"
                 "{pageInfo{hasNextPage endCursor} nodes{address version digest contents{json}}}}}") % SUI_COIN_OBJECT_TYPE
        for _ in range(MAX_COIN_PAGES):
            data = await self._graphql(query, {"a": address, "c": cursor}, environment=environment)
            page = (data.get("address") or {}).get("objects") or {}
            for node in page.get("nodes") or []:
                try:
                    coins.append(CoinRef(
                        str(node["address"]), int(node["version"]), str(node["digest"]),
                        int(((node.get("contents") or {}).get("json") or {})["balance"]),
                    ))
                except (KeyError, TypeError, ValueError) as exc:
                    raise GasNetworkError("Sui returned an invalid coin object.") from exc
            info = page.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return coins
            cursor = info.get("endCursor")
        return coins  # a very fragmented wallet: selection simply works with what was read

    async def _gas_price(self, environment: str) -> int:
        data = await self._graphql("{ epoch { referenceGasPrice } }", environment=environment)
        try:
            price = int((data.get("epoch") or {})["referenceGasPrice"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Sui returned no reference gas price.") from exc
        if price <= 0:
            raise GasNetworkError("Sui returned an invalid reference gas price.")
        return price

    async def _simulate(self, tx_bytes: bytes, environment: str) -> dict[str, Any]:
        data = await self._graphql(
            "query($t:JSON!){simulateTransaction(transaction:$t,checksEnabled:true,doGasSelection:false){%s}}" % _EFFECTS,
            {"t": {"bcs": {"value": base64.b64encode(tx_bytes).decode()}}}, environment=environment,
        )
        effects = (data.get("simulateTransaction") or {}).get("effects")
        if not isinstance(effects, dict):
            raise GasNetworkError("Sui returned no simulation result.")
        if str(effects.get("status")) != "SUCCESS":
            raise GasNetworkError("Sui rejected the simulated SUI transfer.")
        return effects

    # -- readiness hooks (server-side, fail closed) ------------------------------------
    @staticmethod
    async def _stage(stage: str) -> None:
        try:
            await gas_readiness.guard_chain_stage("SUI", None, stage)
        except gas_readiness.ReadinessError as exc:
            raise GasNetworkError(str(exc)) from None

    @staticmethod
    async def _reserve(balance_mist: int, amount_mist: int, fee_mist: int) -> None:
        try:
            await gas_readiness.enforce_reserve(
                "SUI", None, balance=Decimal(balance_mist) / MIST,
                amount=Decimal(amount_mist) / MIST, fee=Decimal(fee_mist) / MIST,
            )
        except gas_readiness.ReadinessError as exc:
            raise GasNetworkError(str(exc)) from None

    # -- estimate ----------------------------------------------------------------------
    async def representative_fee_native(self, address: str, transfer_native: Decimal, environment: str) -> Decimal:
        """Read-only fee for a representative transfer to a throwaway recipient (used by readiness)."""
        amount = int((Decimal(transfer_native) * MIST).to_integral_value(rounding=ROUND_CEILING))
        _, budget, _ = await self._quote(address, "0x" + "ab" * 32, amount, environment)
        return Decimal(budget) / MIST

    async def _quote(self, sender: str, destination: str, amount_mist: int, environment: str) -> tuple[int, int, int]:
        """Return (gas_price, budget, simulated_fee). Simulates the exact transaction shape."""
        coins = await self._coins(sender, environment)
        price = await self._gas_price(environment)
        provisional = select_gas_coins(coins, amount_mist + SIMULATION_BUDGET)
        tx = build_transfer_bytes(sender, destination, amount_mist, provisional, price, SIMULATION_BUDGET)
        effects = await self._simulate(tx, environment)
        summary = ((effects.get("gasEffects") or {}).get("gasSummary")) or {}
        fee = net_fee_mist(summary)
        gross = int(summary.get("computationCost", 0)) + int(summary.get("storageCost", 0))
        budget = max(MIN_BUDGET, int((Decimal(gross) * BUDGET_BUFFER).to_integral_value(rounding=ROUND_CEILING)))
        if budget > SIMULATION_BUDGET:
            raise GasNetworkError("The simulated Sui network fee is unexpectedly large. Try again later.")
        return price, budget, fee

    async def estimate_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        if str(asset).upper() != "SUI":
            raise GasNetworkError("The Sui adapter only supports SUI.")
        target = self.validate_destination(destination)
        amount = Decimal(str(native_amount))
        price_usd = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not price_usd.is_finite() or price_usd <= 0:
            raise GasNetworkError("The SUI amount or live market price is invalid.")
        amount_mist = int(amount * MIST)
        if amount_mist <= 0 or Decimal(amount_mist) != amount * MIST:
            raise GasNetworkError("The SUI amount is not representable in MIST (9 decimal places).")
        await self._stage("quote")
        network = self._network()
        env = network["environment"]
        sender = self.derived_address(env)
        await self._require_identity(env)
        gas_price, budget, _ = await self._quote(sender, target, amount_mist, env)
        balance = await self.native_balance_mist(sender, env)
        await self._reserve(balance, amount_mist, budget)
        if balance < amount_mist + budget:
            raise GasNetworkError("The Sui Gas hot wallet does not have enough SUI for this transfer and its network-fee reserve.")
        fee_native = Decimal(budget) / MIST
        return NativeTransferEstimate(
            asset="SUI", network=network["network"], chain_id=int(network["chain_id"]),
            explorer_url=network["explorer"], wallet_address=sender, destination_address=target,
            gas_limit=budget, max_fee_per_gas=gas_price, network_fee_native=fee_native,
            network_fee_usd=(fee_native * price_usd).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING),
        )

    # -- verification ------------------------------------------------------------------
    @staticmethod
    def _balance_delta(effects: dict[str, Any], owner: str) -> int:
        total = 0
        for node in ((effects.get("balanceChanges") or {}).get("nodes") or []):
            coin = str((node.get("coinType") or {}).get("repr") or "")
            if (node.get("owner") or {}).get("address", "").lower() == owner.lower() and coin.endswith("::sui::SUI"):
                total += int(node.get("amount"))
        return total

    async def fetch_transaction(self, digest: str, environment: str) -> dict[str, Any] | None:
        data = await self._graphql(
            "query($d:String!){transaction(digest:$d){digest sender{address} %s}}" % _EFFECTS,
            {"d": digest}, environment=environment,
        )
        return data.get("transaction")

    def _check_result(self, tx: dict[str, Any] | None, digest: str, estimate: NativeTransferEstimate,
                      destination: str, amount_mist: int) -> NativeTransferResult | None:
        if not tx:
            return None
        effects = tx.get("effects")
        if not isinstance(effects, dict):
            return None
        if str(tx.get("digest") or "") != digest:
            raise GasNetworkError("Sui returned a transaction that does not match the saved digest.", manual_review=True)
        if str((tx.get("sender") or {}).get("address") or "").lower() != estimate.wallet_address.lower():
            raise GasNetworkError("The Sui transaction was not sent by the quoted wallet.", manual_review=True)
        summary = ((effects.get("gasEffects") or {}).get("gasSummary")) or {}
        fee = net_fee_mist(summary)
        status = str(effects.get("status") or "")
        if status == "FAILURE":
            # A failed execution still burns gas; it is a definitive, accounted failure.
            raise GasNetworkError("The SUI transfer failed on-chain.", definitive_failure=True,
                                  actual_network_fee_native=Decimal(fee) / MIST)
        if status != "SUCCESS" or not (effects.get("checkpoint") or {}).get("sequenceNumber"):
            return None  # not executed yet, or executed but not yet checkpointed (finality not reached)
        if self._balance_delta(effects, destination) != amount_mist:
            raise GasNetworkError("The Sui recipient balance change does not match the saved quote.", manual_review=True)
        if self._balance_delta(effects, estimate.wallet_address) != -(amount_mist + fee):
            raise GasNetworkError("The Sui sender balance change does not match amount plus fee.", manual_review=True)
        if Decimal(fee) / MIST > estimate.network_fee_native:
            raise GasNetworkError("The actual Sui fee exceeded the reserved quote; manual reconciliation is required.",
                                  manual_review=True, actual_network_fee_native=Decimal(fee) / MIST)
        return NativeTransferResult(
            tx_hash=digest, explorer_url=f"{estimate.explorer_url}/tx/{digest}",
            gas_used=int(summary.get("computationCost") or 0), effective_gas_price=int(estimate.max_fee_per_gas),
            network_fee_native=Decimal(fee) / MIST,
        )

    async def _wait(self, digest: str, estimate: NativeTransferEstimate, destination: str, amount_mist: int,
                    environment: str, timeout_seconds: int = 90) -> NativeTransferResult | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            try:
                result = self._check_result(await self.fetch_transaction(digest, environment), digest, estimate, destination, amount_mist)
            except GasNetworkError as exc:
                if exc.definitive_failure or exc.manual_review:
                    raise
                result = None
            if result is not None:
                return result
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(3)

    # -- signed-transaction bundle -----------------------------------------------------
    def _encrypt_bundle(self, tx_bytes: bytes, signature: str, digest: str) -> str:
        payload = json.dumps({"tx": base64.b64encode(tx_bytes).decode(), "sig": signature, "digest": digest},
                             separators=(",", ":")).encode()
        return self._fernet().encrypt(payload).decode()

    def _decrypt_bundle(self, encrypted: str) -> tuple[bytes, str, str]:
        try:
            payload = json.loads(self._fernet().decrypt(str(encrypted).encode()).decode())
            return base64.b64decode(payload["tx"], validate=True), str(payload["sig"]), str(payload["digest"])
        except GasNetworkError:
            raise
        except (InvalidToken, ValueError, TypeError, KeyError) as exc:
            raise GasNetworkError("The saved signed Sui transaction could not be authenticated.", manual_review=True) from exc

    def _validate_saved(self, tx_bytes: bytes, signature: str, digest: str, tx_hash: str,
                        estimate: NativeTransferEstimate, destination: str, amount_mist: int) -> None:
        try:
            if digest != tx_hash or transaction_digest(tx_bytes) != tx_hash:
                raise ValueError("digest mismatch")
            if verify_signature(signature, tx_bytes) != estimate.wallet_address.lower():
                raise ValueError("signer mismatch")
            fields = decode_transfer(tx_bytes)
            if (fields["sender"] != estimate.wallet_address.lower() or fields["recipient"] != destination
                    or fields["amount_mist"] != amount_mist or fields["budget"] > estimate.gas_limit
                    or fields["gas_price"] > estimate.max_fee_per_gas):
                raise ValueError("payload mismatch")
        except Exception as exc:
            raise GasNetworkError("The saved Sui transaction does not match its signed Gas quote.", manual_review=True) from exc

    async def _execute(self, tx_bytes: bytes, signature: str, environment: str) -> None:
        data = await self._graphql(
            "mutation($t:Base64!,$s:[Base64!]!){executeTransaction(transactionDataBcs:$t,signatures:$s){effects{digest status}}}",
            {"t": base64.b64encode(tx_bytes).decode(), "s": [signature]}, environment=environment,
        )
        effects = (data.get("executeTransaction") or {}).get("effects")
        if not isinstance(effects, dict):
            raise GasNetworkError("Sui returned no execution result.")

    # -- broadcast ---------------------------------------------------------------------
    async def broadcast_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate, *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        if str(asset).upper() != "SUI" or estimate.asset != "SUI":
            raise GasNetworkError("The saved quote is not a SUI purchase.")
        network = self._network()
        env = network["environment"]
        if env != "testnet" and not MAINNET_BROADCAST_PERMITTED:
            raise GasNetworkError("Sui Mainnet broadcasts are not permitted. No real transaction was sent.", definitive_failure=True)
        if int(estimate.chain_id) != SUI_CHAIN_IDS[env]:
            raise GasNetworkError("The saved Sui quote belongs to a different network.", definitive_failure=True)
        await self._stage("broadcast")
        target = self.validate_destination(destination)
        key = self._private_key(env)
        sender = validate_non_evm_wallet("sui", key)
        if sender.lower() != estimate.wallet_address.lower() or target != estimate.destination_address:
            raise GasNetworkError("The Sui wallet or destination changed after this quote was created.")
        amount = Decimal(str(native_amount))
        amount_mist = int(amount * MIST)
        if amount_mist <= 0 or Decimal(amount_mist) != amount * MIST:
            raise GasNetworkError("The SUI amount is invalid.")
        await self._require_identity(env)
        # Re-check balance, coins and fee immediately before signing.
        coins = await self._coins(sender, env)
        gas_price = await self._gas_price(env)
        budget = int(estimate.gas_limit)
        if gas_price > int(estimate.max_fee_per_gas) * 2:
            raise GasNetworkError("The Sui gas price changed beyond the confirmed quote. Request a new quote.")
        await self._reserve(sum(c.balance for c in coins), amount_mist, budget)
        selected = select_gas_coins(coins, amount_mist + budget)
        tx_bytes = build_transfer_bytes(sender, target, amount_mist, selected, gas_price, budget)
        effects = await self._simulate(tx_bytes, env)
        simulated = net_fee_mist(((effects.get("gasEffects") or {}).get("gasSummary")) or {})
        if Decimal(simulated) / MIST > estimate.network_fee_native:
            raise GasNetworkError("The Sui network fee changed beyond the confirmed quote. Request a new quote.")
        signature = sign_transaction(key, tx_bytes)
        digest = transaction_digest(tx_bytes)
        await persist_before_broadcast(digest, self._encrypt_bundle(tx_bytes, signature, digest))
        try:
            await self._execute(tx_bytes, signature, env)
        except GasNetworkError:
            # Ambiguous: the persisted digest is authoritative; reconcile by digest, never re-create.
            pass
        confirmed = await self._wait(digest, estimate, target, amount_mist, env)
        if confirmed is None:
            raise GasNetworkError("SUI was submitted or may have been submitted and is awaiting finality. The reservation remains held.")
        return confirmed

    # -- reconcile ---------------------------------------------------------------------
    async def reconcile_saved_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        tx_hash: str, encrypted_signed_tx: str, estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset).upper() != "SUI" or estimate.asset != "SUI":
            raise GasNetworkError("The saved quote is not a SUI purchase.")
        env = self._environment()
        if int(estimate.chain_id) != SUI_CHAIN_IDS[env]:
            raise GasNetworkError("The saved Sui quote belongs to a different network.", manual_review=True)
        tx_bytes, signature, digest = self._decrypt_bundle(encrypted_signed_tx)
        target = self.validate_destination(destination)
        amount_mist = int(Decimal(str(native_amount)) * MIST)
        self._validate_saved(tx_bytes, signature, digest, str(tx_hash), estimate, target, amount_mist)
        result = self._check_result(await self.fetch_transaction(digest, env), digest, estimate, target, amount_mist)
        if result is not None:
            return result
        if env != "testnet" and not MAINNET_BROADCAST_PERMITTED:
            return None  # status checks only; nothing is rebroadcast on Mainnet
        await self._stage("rebroadcast")
        # Exact saved bytes only (idempotent: the same digest cannot execute twice).
        try:
            await self._execute(tx_bytes, signature, env)
        except GasNetworkError:
            pass
        return await self._wait(digest, estimate, target, amount_mist, env, timeout_seconds=6)


sui_native_gas_adapter = SuiNativeGasAdapter()
