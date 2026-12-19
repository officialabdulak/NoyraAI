"""Native APT transfer adapter for Aptos Testnet and Mainnet.

Each environment is independently locked by encrypted Super Admin controls.
Chain access is the public Aptos fullnode REST API (``/v1``).  Transactions are
BCS-encoded and signed locally with the maintained ``aptos-sdk`` types
(``RawTransaction``, ``EntryFunction``, ``SignedTransaction``) and the encrypted
Ed25519 hot-wallet seed.  The signed transaction is persisted (encrypted) before it
is submitted, and every recovery path matches by the transaction hash, which is
derived from the exact signed bytes, so a retry can never pay twice.

Asset semantics
---------------
* The transfer is ``0x1::aptos_account::transfer(recipient, amount)``.  It creates the
  recipient account when it does not exist yet (the creation gas is part of the
  simulated fee) and aborts when the recipient refuses direct transfers (the simulation
  then rejects the quote).
* APT is both a legacy ``CoinStore<AptosCoin>`` and the migrated fungible asset in the
  account's *primary* fungible store.  ``/accounts/{a}/balance/0x1::aptos_coin::AptosCoin``
  reports the sum of both and ``aptos_account::transfer`` spends from both, so that is
  the balance used.  APT held only in a *non-primary* fungible store or inside an object
  is not counted and cannot be spent by this adapter (documented limitation).
* The Ed25519 account address must equal its on-chain authentication key, otherwise the
  key was rotated and the derived key can no longer sign for the account; that is refused.

Nothing here runs unless the server-side readiness guards and the purchase route allow it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Any, Awaitable, Callable

import httpx
from cryptography.fernet import Fernet, InvalidToken

from aptos_sdk.account import Account
from aptos_sdk.account_address import AccountAddress
from aptos_sdk.authenticator import Ed25519Authenticator
from aptos_sdk import ed25519
from aptos_sdk.bcs import Deserializer, Serializer
from aptos_sdk.transactions import (
    EntryFunction, RawTransaction, SignedTransaction, TransactionArgument, TransactionPayload,
)

from .config import get_settings
from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult
from . import gas_readiness
from .gas_wallets import validate_non_evm_wallet

OCTA = Decimal(100_000_000)  # 1 APT = 10^8 octas
U64_MAX = 2**64 - 1
APT_COIN_TYPE = "0x1::aptos_coin::AptosCoin"

APTOS_MAINNET_CHAIN_ID = 1
APTOS_TESTNET_CHAIN_ID = 2
APTOS_CHAIN_IDS = {"mainnet": APTOS_MAINNET_CHAIN_ID, "testnet": APTOS_TESTNET_CHAIN_ID}
APTOS_API_URLS = {
    "mainnet": "https://api.mainnet.aptoslabs.com/v1",
    "testnet": "https://api.testnet.aptoslabs.com/v1",
}
APTOS_EXPLORER = "https://explorer.aptoslabs.com"
APTOS_NAMES = {"mainnet": "Aptos Mainnet", "testnet": "Aptos Testnet"}

# Mainnet signing is implemented; the encrypted per-environment readiness lock is authoritative.
# Mainnet remains OFF by default and cannot broadcast until a Super Admin enables it.
MAINNET_BROADCAST_PERMITTED = True

TRANSFER_MODULE = "0x1::aptos_account"
TRANSFER_FUNCTION = "transfer"
TRANSFER_FUNCTION_ID = f"{TRANSFER_MODULE}::{TRANSFER_FUNCTION}"

# Simulation uses a provisional gas ceiling; the quoted ceiling is derived from the result.
SIMULATION_MAX_GAS = 20_000
MIN_MAX_GAS = 2_000
MAX_GAS_BUFFER = Decimal("1.5")
EXPIRATION_SECONDS = 600
EXPIRY_MARGIN_SECONDS = 30
SUCCESS_VM_STATUS = "Executed successfully"

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# Sender -> (sequence number, expiry in unix seconds) of a transaction persisted by this
# process that has not resolved yet.  Prevents a second purchase reusing its sequence number.
_INFLIGHT: dict[str, tuple[int, int]] = {}
_SENDER_LOCKS: dict[str, asyncio.Lock] = {}


def _sender_lock(sender: str) -> asyncio.Lock:
    loop_key = f"{id(asyncio.get_running_loop())}:{sender}"
    lock = _SENDER_LOCKS.get(loop_key)
    if lock is None:
        lock = _SENDER_LOCKS[loop_key] = asyncio.Lock()
    return lock


# ---------------------------------------------------------------- pure helpers

def normalize_address(value: str) -> str:
    """Strict AIP-40 long form: 0x + 64 hex. Framework (special) addresses 0x0-0xf are refused."""
    text = str(value or "").strip()
    if not _ADDRESS_RE.fullmatch(text):
        raise GasNetworkError("Enter a valid Aptos address (0x followed by 64 hexadecimal characters).")
    raw = bytes.fromhex(text[2:])
    if int.from_bytes(raw, "big") < 16:
        raise GasNetworkError("That Aptos address is reserved for the framework and cannot receive Gas.")
    return "0x" + raw.hex()


def _long(address: AccountAddress) -> str:
    return "0x" + bytes(address.address).hex()


def _account(seed_hex: str) -> Account:
    """Account from a raw 32-byte seed (non-AIP-80 hex is expected here; avoids the SDK's stdout notice)."""
    key = ed25519.PrivateKey.from_hex(str(seed_hex).removeprefix("0x"), strict=False)
    return Account(AccountAddress.from_key(key.public_key()), key)


def to_octas(amount: Decimal | int | str) -> int:
    try:
        value = Decimal(str(amount))
    except Exception as exc:
        raise GasNetworkError("The APT amount is invalid.") from exc
    if not value.is_finite() or value <= 0:
        raise GasNetworkError("The APT amount is invalid or not representable in octas (8 decimal places).")
    octas = value * OCTA
    if octas != octas.to_integral_value() or int(octas) > U64_MAX:
        raise GasNetworkError("The APT amount is invalid or not representable in octas (8 decimal places).")
    return int(octas)


def fee_octas(gas_used: int, gas_unit_price: int) -> int:
    return int(gas_used) * int(gas_unit_price)


def derive_address(seed_hex: str) -> str:
    """Address derived through the SDK; must equal the project's wallet-validation derivation."""
    seed = str(seed_hex or "").strip().removeprefix("0x")
    account = _account(seed)
    address = _long(account.account_address)
    if validate_non_evm_wallet("aptos", seed) != address:
        raise GasNetworkError("The configured Aptos Gas hot-wallet key derives inconsistent addresses.")
    return address


def build_raw_transaction(
    sender: str, destination: str, amount_octas: int, sequence_number: int, max_gas_amount: int,
    gas_unit_price: int, expiration_secs: int, chain_id: int,
) -> RawTransaction:
    if amount_octas <= 0 or max_gas_amount <= 0 or gas_unit_price <= 0 or sequence_number < 0 or expiration_secs <= 0:
        raise GasNetworkError("The Aptos transfer parameters are invalid.")
    payload = EntryFunction.natural(
        TRANSFER_MODULE, TRANSFER_FUNCTION, [],
        [
            TransactionArgument(AccountAddress.from_str(destination), Serializer.struct),
            TransactionArgument(int(amount_octas), Serializer.u64),
        ],
    )
    return RawTransaction(
        AccountAddress.from_str(sender), int(sequence_number), TransactionPayload(payload),
        int(max_gas_amount), int(gas_unit_price), int(expiration_secs), int(chain_id),
    )


def sign_transaction(seed_hex: str, raw: RawTransaction) -> SignedTransaction:
    """Ed25519 signature over sha3("APTOS::RawTransaction") || BCS(raw) (via the SDK)."""
    account = _account(seed_hex)
    if account.account_address != raw.sender:
        raise GasNetworkError("The Aptos signing key does not belong to the transaction sender.")
    return SignedTransaction(raw, account.sign_transaction(raw))


def simulation_transaction(seed_hex: str, raw: RawTransaction) -> bytes:
    """Unsigned (all-zero signature) copy used only for /transactions/simulate."""
    account = _account(seed_hex)
    return SignedTransaction(raw, account.sign_simulated_transaction(raw)).bytes()


def transaction_hash(signed_bytes: bytes) -> str:
    """User transaction hash: sha3_256(sha3_256("APTOS::Transaction") || 0x00 || BCS(SignedTransaction))."""
    prefix = hashlib.sha3_256(b"APTOS::Transaction").digest()
    return "0x" + hashlib.sha3_256(prefix + b"\x00" + signed_bytes).hexdigest()


def decode_signed(signed_bytes: bytes) -> dict[str, Any]:
    """Decode and verify a SignedTransaction we built; ValueError for anything but our exact shape."""
    try:
        deserializer = Deserializer(signed_bytes)
        signed = SignedTransaction.deserialize(deserializer)
        if deserializer.remaining() != 0 or signed.bytes() != signed_bytes:
            raise ValueError("trailing or non-canonical bytes")
    except Exception as exc:
        raise ValueError("undecodable transaction") from exc
    raw = signed.transaction
    auth = signed.authenticator.authenticator
    if not isinstance(auth, Ed25519Authenticator):
        raise ValueError("unsupported authenticator")
    if not signed.verify():
        raise ValueError("signature does not verify")
    if AccountAddress.from_key(auth.public_key) != raw.sender:
        raise ValueError("signer is not the sender")
    if raw.payload.variant != TransactionPayload.SCRIPT_FUNCTION:
        raise ValueError("unexpected payload type")
    entry: EntryFunction = raw.payload.value
    if (_long(entry.module.address) != "0x" + "00" * 31 + "01" or entry.module.name != "aptos_account"
            or entry.function != TRANSFER_FUNCTION or entry.ty_args or len(entry.args) != 2
            or len(entry.args[0]) != 32 or len(entry.args[1]) != 8):
        raise ValueError("unexpected entry function")
    return {
        "sender": _long(raw.sender),
        "recipient": "0x" + entry.args[0].hex(),
        "amount_octas": int.from_bytes(entry.args[1], "little"),
        "sequence_number": int(raw.sequence_number),
        "max_gas_amount": int(raw.max_gas_amount),
        "gas_unit_price": int(raw.gas_unit_price),
        "expiration_secs": int(raw.expiration_timestamps_secs),
        "chain_id": int(raw.chain_id),
        "hash": transaction_hash(signed_bytes),
    }


def _int(value: Any, what: str) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise GasNetworkError(f"Aptos returned an invalid {what}.", manual_review=True) from exc


def _same_address(a: Any, b: str) -> bool:
    try:
        return AccountAddress.from_str_relaxed(str(a)) == AccountAddress.from_str_relaxed(str(b))
    except Exception:
        return False


@dataclass(frozen=True)
class LedgerMeta:
    ledger_version: int | None
    timestamp_secs: int | None  # from the same response (node) that produced the data


class AptosNativeGasAdapter:
    """Native APT adapter: local signing, simulation-based fees, hash reconciliation."""

    # -- environment -------------------------------------------------------------------
    def _environment(self) -> str:
        return "testnet" if bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY) else "mainnet"

    def _network(self, environment: str | None = None) -> dict[str, Any]:
        env = environment or self._environment()
        return {
            "environment": env, "network": APTOS_NAMES[env], "chain_id": APTOS_CHAIN_IDS[env],
            "api_url": APTOS_API_URLS[env], "explorer": APTOS_EXPLORER, "testnet": env == "testnet",
        }

    def explorer_tx_url(self, tx_hash: str, environment: str | None = None) -> str:
        suffix = "" if (environment or self._environment()) == "mainnet" else "?network=testnet"
        return f"{APTOS_EXPLORER}/txn/{tx_hash}{suffix}"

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
        key = str(wallets.get(f"aptos:{env}") or "").strip()
        if not key or key == "0":
            raise GasNetworkError("The Aptos Gas hot wallet is not configured for this network.")
        try:
            validate_non_evm_wallet("aptos", key)
        except Exception:
            raise GasNetworkError("The configured Aptos Gas hot-wallet key is invalid.") from None
        return key.removeprefix("0x").lower()

    def derived_address(self, environment: str | None = None) -> str:
        return derive_address(self._private_key(environment))

    def validate_private_key(self, value: str) -> str:
        try:
            return validate_non_evm_wallet("aptos", value)
        except Exception as exc:
            raise GasNetworkError("Send a valid 32-byte Aptos Ed25519 seed (64 hex characters).") from exc

    def _fernet(self) -> Fernet:
        key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
        if not key:
            raise GasNetworkError("The wallet encryption key is not configured.")
        try:
            return Fernet(key.encode())
        except Exception as exc:
            raise GasNetworkError("The wallet encryption key is invalid.") from exc

    # -- chain access (REST) -----------------------------------------------------------
    async def _request(
        self, method: str, path: str, *, environment: str | None = None, content: bytes | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, Any, LedgerMeta]:
        """Return (status, json body, ledger meta from the same response headers). Never raises on 4xx."""
        url = self._network(environment)["api_url"] + path
        headers = {"Accept": "application/json"}
        if content is not None:
            headers["Content-Type"] = "application/x.aptos.signed_transaction+bcs"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=7.0)) as client:
                response = await client.request(method, url, content=content, headers=headers, params=params)
        except Exception as exc:
            raise GasNetworkError("Could not reach the selected Aptos endpoint.") from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise GasNetworkError("The Aptos endpoint is temporarily unavailable.")
        try:
            body = response.json()
        except ValueError:
            body = None
        ts = response.headers.get("x-aptos-ledger-timestampusec")
        version = response.headers.get("x-aptos-ledger-version")
        meta = LedgerMeta(
            int(version) if version and version.isdigit() else None,
            int(ts) // 1_000_000 if ts and ts.isdigit() else None,
        )
        return response.status_code, body, meta

    async def _get_ok(self, path: str, environment: str, what: str) -> Any:
        status, body, _ = await self._request("GET", path, environment=environment)
        if status != 200 or body is None:
            raise GasNetworkError(f"Aptos returned an error while reading the {what}.")
        return body

    async def ledger_info(self, environment: str | None = None) -> dict[str, Any]:
        body = await self._get_ok("", environment or self._environment(), "ledger state")
        if not isinstance(body, dict):
            raise GasNetworkError("Aptos returned an invalid ledger state.")
        return body

    async def chain_identity(self, environment: str | None = None) -> int:
        info = await self.ledger_info(environment)
        try:
            return int(info["chain_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned an invalid chain ID.") from exc

    async def _require_identity(self, environment: str) -> dict[str, Any]:
        info = await self.ledger_info(environment)
        try:
            identity = int(info["chain_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned an invalid chain ID.") from exc
        if identity != APTOS_CHAIN_IDS[environment]:
            raise GasNetworkError(
                f"The Aptos endpoint reports chain {identity}, expected {APTOS_CHAIN_IDS[environment]} "
                f"for {APTOS_NAMES[environment]}."
            )
        return info

    @staticmethod
    def _ledger_seconds(info: dict[str, Any]) -> int:
        try:
            return int(info["ledger_timestamp"]) // 1_000_000
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned an invalid ledger timestamp.") from exc

    async def account_state(self, address: str, environment: str) -> tuple[int, str]:
        """Return (sequence_number, authentication_key). A missing account is refused."""
        status, body, _ = await self._request("GET", f"/accounts/{address}", environment=environment)
        if status == 404:
            raise GasNetworkError("The Aptos Gas hot wallet account does not exist on this network yet. Fund it first.")
        if status != 200 or not isinstance(body, dict):
            raise GasNetworkError("Aptos returned an error while reading the Gas wallet account.")
        try:
            return int(body["sequence_number"]), str(body["authentication_key"]).lower()
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned an invalid account resource.") from exc

    async def _verified_account_state(self, address: str, environment: str) -> int:
        """Sequence number, after proving the address still authenticates with its derived key."""
        sequence, auth_key = await self.account_state(address, environment)
        if not _same_address(auth_key, address):
            raise GasNetworkError(
                "The Aptos Gas wallet's authentication key was rotated; the configured key can no longer sign for it."
            )
        return sequence

    async def native_balance_octas(self, address: str, environment: str | None = None) -> int:
        """APT spendable by aptos_account::transfer: legacy CoinStore plus the primary fungible store."""
        env = environment or self._environment()
        status, body, _ = await self._request("GET", f"/accounts/{address}/balance/{APT_COIN_TYPE}", environment=env)
        if status == 404:
            return 0
        if status != 200 or isinstance(body, bool):
            raise GasNetworkError("Aptos returned an error while reading the Gas wallet balance.")
        try:
            value = int(str(body))
        except (TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned an invalid balance.") from exc
        if value < 0:
            raise GasNetworkError("Aptos returned an invalid balance.")
        return value

    async def _gas_price(self, environment: str) -> int:
        body = await self._get_ok("/estimate_gas_price", environment, "gas price")
        try:
            price = int(body["gas_estimate"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GasNetworkError("Aptos returned no gas price estimate.") from exc
        if price <= 0:
            raise GasNetworkError("Aptos returned an invalid gas price estimate.")
        return price

    async def _simulate(self, seed_hex: str, raw: RawTransaction, environment: str) -> dict[str, Any]:
        status, body, _ = await self._request(
            "POST", "/transactions/simulate", environment=environment, content=simulation_transaction(seed_hex, raw),
        )
        if status >= 400 or not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict):
            raise GasNetworkError("Aptos rejected the simulated APT transfer.")
        result = body[0]
        if result.get("success") is not True:
            raise GasNetworkError("Aptos rejected the simulated APT transfer (the recipient may not accept it).")
        return result

    # -- readiness hooks (server-side, fail closed) ------------------------------------
    @staticmethod
    async def _stage(stage: str) -> None:
        try:
            await gas_readiness.guard_chain_stage("APT", None, stage)
        except gas_readiness.ReadinessError as exc:
            raise GasNetworkError(str(exc)) from None

    @staticmethod
    async def _reserve(balance_octas: int, amount_octas: int, fee: int) -> None:
        try:
            await gas_readiness.enforce_reserve(
                "APT", None, balance=Decimal(balance_octas) / OCTA,
                amount=Decimal(amount_octas) / OCTA, fee=Decimal(fee) / OCTA,
            )
        except gas_readiness.ReadinessError as exc:
            raise GasNetworkError(str(exc)) from None

    # -- estimate ----------------------------------------------------------------------
    async def representative_fee_native(self, address: str, transfer_native: Decimal, environment: str) -> Decimal:
        """Read-only fee ceiling for a representative transfer to a throwaway recipient (used by readiness)."""
        amount = int((Decimal(transfer_native) * OCTA).to_integral_value(rounding=ROUND_CEILING))
        _, max_gas, price, _ = await self._quote(address, "0x" + "ab" * 32, amount, environment)
        return Decimal(max_gas * price) / OCTA

    async def _quote(self, sender: str, destination: str, amount_octas: int, environment: str,
                     seed_hex: str | None = None) -> tuple[int, int, int, int]:
        """Return (sequence, max_gas_amount, gas_unit_price, simulated_fee_octas)."""
        sequence = await self._verified_account_state(sender, environment)
        price = await self._gas_price(environment)
        info = await self.ledger_info(environment)
        expiry = self._ledger_seconds(info) + EXPIRATION_SECONDS
        raw = build_raw_transaction(sender, destination, amount_octas, sequence, SIMULATION_MAX_GAS, price,
                                    expiry, APTOS_CHAIN_IDS[environment])
        result = await self._simulate(seed_hex or self._private_key(environment), raw, environment)
        gas_used = _int(result.get("gas_used"), "gas usage")
        if gas_used <= 0:
            raise GasNetworkError("Aptos returned no gas usage for the simulation.")
        max_gas = max(MIN_MAX_GAS, int((Decimal(gas_used) * MAX_GAS_BUFFER).to_integral_value(rounding=ROUND_CEILING)))
        if max_gas > SIMULATION_MAX_GAS:
            raise GasNetworkError("The simulated Aptos network fee is unexpectedly large. Try again later.")
        return sequence, max_gas, price, fee_octas(gas_used, price)

    async def estimate_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        if str(asset).upper() != "APT":
            raise GasNetworkError("The Aptos adapter only supports APT.")
        target = self.validate_destination(destination)
        price_usd = Decimal(str(market_price_usd))
        if not price_usd.is_finite() or price_usd <= 0:
            raise GasNetworkError("The APT live market price is invalid.")
        amount_octas = to_octas(native_amount)
        await self._stage("quote")
        network = self._network()
        env = network["environment"]
        key = self._private_key(env)
        sender = derive_address(key)
        if target == sender:
            raise GasNetworkError("The destination cannot be the Gas hot wallet.")
        await self._require_identity(env)
        _, max_gas, gas_price, _ = await self._quote(sender, target, amount_octas, env, key)
        balance = await self.native_balance_octas(sender, env)
        ceiling = max_gas * gas_price
        await self._reserve(balance, amount_octas, ceiling)
        if balance < amount_octas + ceiling:
            raise GasNetworkError("The Aptos Gas hot wallet does not have enough APT for this transfer and its network-fee reserve.")
        fee_native = Decimal(ceiling) / OCTA
        return NativeTransferEstimate(
            asset="APT", network=network["network"], chain_id=int(network["chain_id"]),
            explorer_url=network["explorer"], wallet_address=sender, destination_address=target,
            gas_limit=max_gas, max_fee_per_gas=gas_price, network_fee_native=fee_native,
            network_fee_usd=(fee_native * price_usd).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING),
        )

    # -- verification ------------------------------------------------------------------
    async def fetch_transaction(self, tx_hash: str, environment: str) -> tuple[dict[str, Any] | None, LedgerMeta]:
        """Return (transaction or None when unknown, meta of the answering node)."""
        if not _HASH_RE.fullmatch(str(tx_hash)):
            raise GasNetworkError("The Aptos transaction hash is invalid.", manual_review=True)
        status, body, meta = await self._request("GET", f"/transactions/by_hash/{tx_hash}", environment=environment)
        if status == 404:
            return None, meta
        if status != 200 or not isinstance(body, dict):
            raise GasNetworkError("Aptos returned an error while reading the transaction.")
        return body, meta

    @staticmethod
    def _deposit_amounts(tx: dict[str, Any], recipient: str) -> list[int]:
        """Amounts of deposit-style events (coin or fungible asset) attributable to the recipient or unattributed."""
        amounts: list[int] = []
        for event in tx.get("events") or []:
            etype = str(event.get("type") or "")
            data = event.get("data") or {}
            if not (etype.endswith("::fungible_asset::Deposit") or etype.endswith("::coin::CoinDeposit")
                    or etype.endswith("::coin::DepositEvent")):
                continue
            account = data.get("account")
            if account is not None and not _same_address(account, recipient):
                continue
            try:
                amounts.append(int(str(data["amount"])))
            except (KeyError, TypeError, ValueError):
                continue
        return amounts

    def _check_result(self, tx: dict[str, Any] | None, meta: LedgerMeta, saved: dict[str, Any],
                      estimate: NativeTransferEstimate, environment: str) -> NativeTransferResult | None:
        """None while pending/unknown; raises for failures and mismatches; a result only when final."""
        if tx is None or str(tx.get("type")) == "pending_transaction":
            return None
        if str(tx.get("type")) != "user_transaction":
            raise GasNetworkError("Aptos returned an unexpected transaction type.", manual_review=True)
        tx_hash = saved["hash"]
        if str(tx.get("hash") or "").lower() != tx_hash:
            raise GasNetworkError("Aptos returned a transaction that does not match the saved hash.", manual_review=True)
        if not _same_address(tx.get("sender"), estimate.wallet_address):
            raise GasNetworkError("The Aptos transaction was not sent by the quoted wallet.", manual_review=True)
        payload = tx.get("payload") or {}
        args = payload.get("arguments") or []
        if (str(payload.get("function")) != TRANSFER_FUNCTION_ID or payload.get("type_arguments")
                or len(args) != 2 or not _same_address(args[0], saved["recipient"])
                or str(args[1]) != str(saved["amount_octas"])):
            raise GasNetworkError("The Aptos transaction payload does not match the saved Gas quote.", manual_review=True)
        if (_int(tx.get("sequence_number"), "sequence number") != saved["sequence_number"]
                or _int(tx.get("max_gas_amount"), "gas limit") != saved["max_gas_amount"]
                or _int(tx.get("gas_unit_price"), "gas price") != saved["gas_unit_price"]
                or _int(tx.get("expiration_timestamp_secs"), "expiration") != saved["expiration_secs"]):
            raise GasNetworkError("The Aptos transaction parameters do not match the saved transaction.", manual_review=True)
        gas_used = _int(tx.get("gas_used"), "gas usage")
        unit_price = _int(tx.get("gas_unit_price"), "gas price")
        fee = fee_octas(gas_used, unit_price)
        if gas_used < 0 or gas_used > saved["max_gas_amount"]:
            raise GasNetworkError("Aptos reported impossible gas usage.", manual_review=True)
        if tx.get("success") is not True:
            # A failed execution still burns gas; it is a definitive, accounted failure.
            raise GasNetworkError("The APT transfer failed on-chain.", definitive_failure=True,
                                  actual_network_fee_native=Decimal(fee) / OCTA)
        if str(tx.get("vm_status") or "") != SUCCESS_VM_STATUS:
            raise GasNetworkError("Aptos reported an unexpected execution status.", manual_review=True,
                                  actual_network_fee_native=Decimal(fee) / OCTA)
        deposits = self._deposit_amounts(tx, saved["recipient"])
        if deposits and saved["amount_octas"] not in deposits:
            raise GasNetworkError("The Aptos deposit event does not match the saved quote.", manual_review=True,
                                  actual_network_fee_native=Decimal(fee) / OCTA)
        # Aptos commits are final (BFT): final once the answering node's ledger covers the transaction.
        version = _int(tx.get("version"), "version")
        if meta.ledger_version is not None and meta.ledger_version < version:
            return None
        if Decimal(fee) / OCTA > estimate.network_fee_native:
            raise GasNetworkError("The actual Aptos fee exceeded the reserved quote; manual reconciliation is required.",
                                  manual_review=True, actual_network_fee_native=Decimal(fee) / OCTA)
        return NativeTransferResult(
            tx_hash=tx_hash, explorer_url=self.explorer_tx_url(tx_hash, environment),
            gas_used=gas_used, effective_gas_price=unit_price, network_fee_native=Decimal(fee) / OCTA,
        )

    async def _resolve_unknown(self, saved: dict[str, Any], meta: LedgerMeta, environment: str) -> dict[str, Any] | None:
        """The hash is unknown. Prove it can never commit before telling anyone it did not execute.

        Returns the committed transaction if the sequence number turns out to hold our hash;
        raises a definitive failure only when the answering node is past expiry and the sequence
        number was not consumed by our transaction; otherwise returns None (keep waiting) or
        raises manual_review when the evidence is inconclusive.
        """
        if meta.timestamp_secs is None or meta.timestamp_secs <= saved["expiration_secs"] + EXPIRY_MARGIN_SECONDS:
            return None
        sequence, _ = await self.account_state(saved["sender"], environment)
        if sequence > saved["sequence_number"]:
            status, body, _ = await self._request(
                "GET", f"/accounts/{saved['sender']}/transactions", environment=environment,
                params={"start": saved["sequence_number"], "limit": 1},
            )
            if status != 200 or not isinstance(body, list) or len(body) != 1:
                raise GasNetworkError(
                    "The saved Aptos transaction expired but its sequence number was used and could not be inspected.",
                    manual_review=True)
            if str(body[0].get("hash") or "").lower() == saved["hash"]:
                return body[0]
            if _int(body[0].get("sequence_number"), "sequence number") != saved["sequence_number"]:
                raise GasNetworkError("Aptos returned an unexpected account transaction.", manual_review=True)
        _INFLIGHT.pop(saved["sender"], None)
        raise GasNetworkError(
            "The Aptos transaction expired without being committed. No APT was sent.",
            definitive_failure=True,
        )

    async def _poll_once(self, saved: dict[str, Any], estimate: NativeTransferEstimate,
                         environment: str) -> NativeTransferResult | None:
        tx, meta = await self.fetch_transaction(saved["hash"], environment)
        if tx is None:
            tx = await self._resolve_unknown(saved, meta, environment)
        result = self._check_result(tx, meta, saved, estimate, environment)
        if result is not None:
            _INFLIGHT.pop(saved["sender"], None)
        return result

    async def _wait(self, saved: dict[str, Any], estimate: NativeTransferEstimate, environment: str,
                    timeout_seconds: int = 90) -> NativeTransferResult | None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            try:
                result = await self._poll_once(saved, estimate, environment)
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
    def _encrypt_bundle(self, signed_bytes: bytes, tx_hash: str) -> str:
        payload = json.dumps({"tx": signed_bytes.hex(), "hash": tx_hash}, separators=(",", ":")).encode()
        return self._fernet().encrypt(payload).decode()

    def _decrypt_bundle(self, encrypted: str) -> tuple[bytes, str]:
        try:
            payload = json.loads(self._fernet().decrypt(str(encrypted).encode()).decode())
            return bytes.fromhex(payload["tx"]), str(payload["hash"])
        except GasNetworkError:
            raise
        except (InvalidToken, ValueError, TypeError, KeyError) as exc:
            raise GasNetworkError("The saved signed Aptos transaction could not be authenticated.", manual_review=True) from exc

    def _validate_saved(self, signed_bytes: bytes, bundle_hash: str, tx_hash: str, estimate: NativeTransferEstimate,
                        destination: str, amount_octas: int) -> dict[str, Any]:
        try:
            fields = decode_signed(signed_bytes)
            if not (fields["hash"] == bundle_hash == str(tx_hash).lower()):
                raise ValueError("hash mismatch")
            if (fields["sender"] != estimate.wallet_address.lower() or fields["recipient"] != destination
                    or fields["amount_octas"] != amount_octas or fields["max_gas_amount"] > estimate.gas_limit
                    or fields["gas_unit_price"] > estimate.max_fee_per_gas or fields["chain_id"] != estimate.chain_id):
                raise ValueError("payload mismatch")
        except Exception as exc:
            raise GasNetworkError("The saved Aptos transaction does not match its signed Gas quote.", manual_review=True) from exc
        return fields

    async def _submit(self, signed_bytes: bytes, expected_hash: str, environment: str) -> None:
        status, body, _ = await self._request("POST", "/transactions", environment=environment, content=signed_bytes)
        if status >= 400:
            # Ambiguous by design (e.g. SEQUENCE_NUMBER_TOO_OLD also answers a duplicate of a committed transaction).
            raise GasNetworkError("Aptos did not accept the submission.")
        if isinstance(body, dict) and str(body.get("hash") or "").lower() != expected_hash:
            raise GasNetworkError("Aptos acknowledged a different transaction hash.", manual_review=True)

    # -- broadcast ---------------------------------------------------------------------
    async def broadcast_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate, *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        if str(asset).upper() != "APT" or estimate.asset != "APT":
            raise GasNetworkError("The saved quote is not an APT purchase.")
        network = self._network()
        env = network["environment"]
        if env != "testnet" and not MAINNET_BROADCAST_PERMITTED:
            raise GasNetworkError("Aptos Mainnet broadcasts are not permitted. No real transaction was sent.",
                                  definitive_failure=True)
        if int(estimate.chain_id) != APTOS_CHAIN_IDS[env]:
            raise GasNetworkError("The saved Aptos quote belongs to a different network.", definitive_failure=True)
        await self._stage("broadcast")
        target = self.validate_destination(destination)
        amount_octas = to_octas(native_amount)
        key = self._private_key(env)
        sender = derive_address(key)
        if sender != estimate.wallet_address.lower() or target != estimate.destination_address:
            raise GasNetworkError("The Aptos wallet or destination changed after this quote was created.")
        async with _sender_lock(sender):
            info = await self._require_identity(env)
            sequence = await self._verified_account_state(sender, env)
            pending = _INFLIGHT.get(sender)
            if pending and pending[1] > time.time() and pending[0] >= sequence:
                raise GasNetworkError("The Aptos Gas wallet has an unresolved transaction. Try again shortly.")
            gas_price = int(estimate.max_fee_per_gas)
            if await self._gas_price(env) > gas_price * 2:
                raise GasNetworkError("The Aptos gas price changed beyond the confirmed quote. Request a new quote.")
            max_gas = int(estimate.gas_limit)
            ceiling = max_gas * gas_price
            balance = await self.native_balance_octas(sender, env)
            await self._reserve(balance, amount_octas, ceiling)
            if balance < amount_octas + ceiling:
                raise GasNetworkError("The Aptos Gas hot wallet does not have enough APT for this transfer and its network-fee reserve.")
            expiry = self._ledger_seconds(info) + EXPIRATION_SECONDS
            raw = build_raw_transaction(sender, target, amount_octas, sequence, max_gas, gas_price, expiry,
                                        APTOS_CHAIN_IDS[env])
            simulated = await self._simulate(key, raw, env)
            if fee_octas(_int(simulated.get("gas_used"), "gas usage"), gas_price) > ceiling:
                raise GasNetworkError("The Aptos network fee changed beyond the confirmed quote. Request a new quote.")
            signed = sign_transaction(key, raw)
            signed_bytes = signed.bytes()
            tx_hash = transaction_hash(signed_bytes)
            saved = decode_signed(signed_bytes)
            await persist_before_broadcast(tx_hash, self._encrypt_bundle(signed_bytes, tx_hash))
            _INFLIGHT[sender] = (sequence, expiry)
            try:
                await self._submit(signed_bytes, tx_hash, env)
            except GasNetworkError:
                # Ambiguous: the persisted hash is authoritative; reconcile by hash, never re-create.
                pass
            confirmed = await self._wait(saved, estimate, env)
        if confirmed is None:
            raise GasNetworkError("APT was submitted or may have been submitted and is awaiting confirmation. The reservation remains held.")
        return confirmed

    # -- reconcile ---------------------------------------------------------------------
    async def reconcile_saved_transfer(
        self, asset: str, destination: str, native_amount: Decimal | int | str,
        tx_hash: str, encrypted_signed_tx: str, estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset).upper() != "APT" or estimate.asset != "APT":
            raise GasNetworkError("The saved quote is not an APT purchase.")
        env = self._environment()
        if int(estimate.chain_id) != APTOS_CHAIN_IDS[env]:
            raise GasNetworkError("The saved Aptos quote belongs to a different network.", manual_review=True)
        signed_bytes, bundle_hash = self._decrypt_bundle(encrypted_signed_tx)
        target = self.validate_destination(destination)
        saved = self._validate_saved(signed_bytes, bundle_hash, str(tx_hash), estimate, target, to_octas(native_amount))
        info = await self._require_identity(env)
        result = await self._poll_once(saved, estimate, env)
        if result is not None:
            return result
        if env != "testnet" and not MAINNET_BROADCAST_PERMITTED:
            return None  # status checks only; nothing is rebroadcast on Mainnet
        if self._ledger_seconds(info) >= saved["expiration_secs"]:
            return None  # expired transactions can never commit; _poll_once already decided
        await self._stage("rebroadcast")
        # Exact saved bytes only (idempotent: the same hash cannot execute twice).
        try:
            await self._submit(signed_bytes, saved["hash"], env)
        except GasNetworkError as exc:
            if exc.manual_review:
                raise
        return await self._wait(saved, estimate, env, timeout_seconds=6)


aptos_native_gas_adapter = AptosNativeGasAdapter()
