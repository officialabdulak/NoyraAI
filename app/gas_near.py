"""NEAR Testnet primitives. Broadcast remains disabled until adapter integration is complete."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import httpx
import struct
from dataclasses import dataclass

from solders.keypair import Keypair

from .gas_wallets import _base58_decode, _base58_encode, _near_keypair, validate_near_destination

TESTNET_RPC = "https://rpc.testnet.near.org"
MAINNET_BROADCAST_PERMITTED = False
YOCTO_PER_NEAR = 10**24


def _borsh_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) > 64:
        raise ValueError("NEAR account ID exceeds the protocol length limit.")
    return struct.pack("<I", len(raw)) + raw


def build_transfer_transaction(
    *,
    signer_id: str,
    receiver_id: str,
    public_key: bytes,
    nonce: int,
    block_hash: str,
    amount_yocto: int,
) -> bytes:
    """Build the canonical NEAR TransactionV0 Borsh bytes for one Transfer action."""
    signer = validate_near_destination(signer_id)
    receiver = validate_near_destination(receiver_id)
    if len(public_key) != 32:
        raise ValueError("NEAR Ed25519 public key must be exactly 32 bytes.")
    if isinstance(nonce, bool) or int(nonce) <= 0 or int(nonce) >= 2**64:
        raise ValueError("NEAR access-key nonce is outside the supported u64 range.")
    if isinstance(amount_yocto, bool) or int(amount_yocto) <= 0 or int(amount_yocto) >= 2**128:
        raise ValueError("NEAR transfer amount is outside the supported u128 range.")
    try:
        block = _base58_decode(str(block_hash))
    except Exception as exc:
        raise ValueError("NEAR recent block hash is invalid Base58.") from exc
    if len(block) != 32:
        raise ValueError("NEAR recent block hash must decode to exactly 32 bytes.")

    # TransactionV0 fields follow nearcore's Borsh struct order.
    # PublicKey::ED25519 = enum variant 0; Action::Transfer = variant 3.
    return b"".join((
        _borsh_string(signer),
        b"\x00",
        public_key,
        struct.pack("<Q", int(nonce)),
        _borsh_string(receiver),
        block,
        struct.pack("<I", 1),
        b"\x03",
        int(amount_yocto).to_bytes(16, "little"),
    ))


@dataclass(frozen=True)
class SignedNearTransfer:
    transaction_bytes: bytes
    signed_bytes: bytes
    transaction_hash: str
    signed_base64: str


def sign_transfer_transaction(
    *,
    private_key: str,
    signer_id: str,
    receiver_id: str,
    nonce: int,
    block_hash: str,
    amount_yocto: int,
) -> SignedNearTransfer:
    """Sign SHA-256(Borsh(TransactionV0)); this function does not broadcast."""
    pair = _near_keypair(private_key)
    transaction = build_transfer_transaction(
        signer_id=signer_id,
        receiver_id=receiver_id,
        public_key=bytes(pair.pubkey()),
        nonce=nonce,
        block_hash=block_hash,
        amount_yocto=amount_yocto,
    )
    digest = hashlib.sha256(transaction).digest()
    signature = bytes(pair.sign_message(digest))
    if len(signature) != 64:
        raise ValueError("NEAR Ed25519 signer returned an invalid signature length.")
    signed = transaction + b"\x00" + signature
    tx_hash = _base58_encode(digest)
    return SignedNearTransfer(
        transaction_bytes=transaction,
        signed_bytes=signed,
        transaction_hash=tx_hash,
        signed_base64=base64.b64encode(signed).decode("ascii"),
    )


async def probe_testnet(*, client_factory=httpx.AsyncClient):
    try:
        async with client_factory(timeout=12.0) as client:
            response = await client.post(TESTNET_RPC, json={"jsonrpc": "2.0", "id": "noyra", "method": "status", "params": []})
            response.raise_for_status()
            payload = response.json()
        result = payload.get("result") or {}
        sync = result.get("sync_info") or {}
        chain = str(result.get("chain_id") or "")
        height = str(sync.get("latest_block_height") or "")
        if chain != "testnet" or not height.isdigit() or int(height) <= 0:
            raise RuntimeError("Unexpected NEAR network identity or height.")
        return {"chain_id": chain, "height": int(height), "reachable": True, "signing_enabled": False,
                "broadcast_enabled": False, "user_purchases_enabled": False}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"NEAR Testnet probe failed: {type(exc).__name__}") from exc


async def _rpc(client, method: str, params):
    response = await client.post(TESTNET_RPC, json={"jsonrpc": "2.0", "id": "noyra", "method": method, "params": params})
    response.raise_for_status()
    payload = response.json()
    if payload.get("error") or "result" not in payload:
        raise RuntimeError(f"NEAR RPC request failed: {method}")
    return payload["result"]


async def fetch_signing_context(account_id: str, public_key: str, *, client_factory=httpx.AsyncClient):
    """Read the account access-key nonce and recent Testnet block hash; never signs or broadcasts."""
    account = validate_near_destination(account_id)
    if not str(public_key).startswith("ed25519:"):
        raise ValueError("Only NEAR Ed25519 access keys are supported.")
    async with client_factory(timeout=12.0) as client:
        access = await _rpc(client, "query", {
            "request_type": "view_access_key", "finality": "final",
            "account_id": account, "public_key": str(public_key),
        })
        status = await _rpc(client, "status", [])
    nonce = access.get("nonce")
    sync = status.get("sync_info") or {}
    block_hash = str(sync.get("latest_block_hash") or "")
    height = sync.get("latest_block_height")
    if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
        raise RuntimeError("NEAR returned an invalid access-key nonce.")
    if len(_base58_decode(block_hash)) != 32:
        raise RuntimeError("NEAR returned an invalid recent block hash.")
    if not str(height or "").isdigit() or int(height) <= 0:
        raise RuntimeError("NEAR returned an invalid recent block height.")
    return {"nonce": nonce + 1, "block_hash": block_hash, "block_height": int(height)}


async def fetch_balance_yocto(account_id: str, *, client_factory=httpx.AsyncClient) -> int:
    """Read the NEAR Testnet account liquid balance in yoctoNEAR."""
    account = validate_near_destination(account_id)
    async with client_factory(timeout=12.0) as client:
        result = await _rpc(client, "query", {
            "request_type": "view_account", "finality": "final", "account_id": account,
        })
    amount = result.get("amount")
    if not isinstance(amount, str) or not amount.isdigit():
        raise RuntimeError("NEAR returned an invalid account balance.")
    return int(amount)


# ---------------------------------------------------------------------------
# Complete native Gas lifecycle. NEAR has a string chain identity rather than
# an EVM-style integer chain ID; zero is the DB compatibility sentinel only.
NEAR_TESTNET_RPC = TESTNET_RPC
NEAR_MAINNET_RPC = "https://rpc.mainnet.near.org"
NEAR_MAINNET_DB_ID = 0
NEAR_TESTNET_DB_ID = -1
NEAR_EXPLORER = "https://nearblocks.io/txns/"


def _near_db_id(environment: str) -> int:
    return NEAR_TESTNET_DB_ID if str(environment).lower() == "testnet" else NEAR_MAINNET_DB_ID


async def _near_readiness_reserve(balance_yocto: int, amount_yocto: int, fee_yocto: int, environment: str) -> None:
    from decimal import Decimal
    from . import gas_readiness
    try:
        await gas_readiness.enforce_reserve(
            "NEAR", _near_db_id(environment),
            balance=Decimal(balance_yocto) / Decimal(YOCTO_PER_NEAR),
            amount=Decimal(amount_yocto) / Decimal(YOCTO_PER_NEAR),
            fee=Decimal(fee_yocto) / Decimal(YOCTO_PER_NEAR),
        )
    except gas_readiness.ReadinessError as exc:
        from .gas_networks import GasNetworkError
        raise GasNetworkError(str(exc)) from None


def _near_environment() -> str:
    from .config import get_settings
    return "testnet" if bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY) else "mainnet"


def _near_rpc_url(environment: str | None = None) -> str:
    env = str(environment or _near_environment()).strip().lower()
    if env not in {"mainnet", "testnet"}:
        raise ValueError("Unsupported NEAR environment.")
    return NEAR_TESTNET_RPC if env == "testnet" else NEAR_MAINNET_RPC


async def _rpc_at(client, url: str, method: str, params):
    response = await client.post(
        url,
        json={"jsonrpc": "2.0", "id": "noyra", "method": method, "params": params},
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error") or "result" not in payload:
        error = payload.get("error") or {}
        message = str(error.get("message") or error.get("cause") or method)
        raise RuntimeError(f"NEAR RPC {method} failed: {message[:180]}")
    return payload["result"]


def _near_wallet(environment: str | None = None) -> tuple[str, str, Keypair]:
    """Load the environment-specific NEAR signer from encrypted DB settings."""
    from .config import get_settings
    env = str(environment or _near_environment()).strip().lower()
    try:
        wallet_map = __import__("json").loads(str(get_settings().GAS_NON_EVM_WALLETS_JSON or "{}"))
    except Exception as exc:
        raise RuntimeError("Encrypted NEAR wallet settings are invalid.") from exc
    if not isinstance(wallet_map, dict):
        raise RuntimeError("Encrypted NEAR wallet settings are invalid.")
    entry = wallet_map.get(f"near:{env}")
    # A legacy key-only record cannot safely sign: NEAR requires its account ID.
    if isinstance(entry, dict):
        account_id = validate_near_destination(str(entry.get("account_id") or ""))
        private_key = str(entry.get("private_key") or "").strip()
    else:
        raise RuntimeError(
            f"NEAR {env} wallet needs its signer account ID. Re-save it in Gas Wallets."
        )
    pair = _near_keypair(private_key)
    public_key = "ed25519:" + _base58_encode(bytes(pair.pubkey()))
    return account_id, public_key, pair


async def _near_protocol_fee(client, url: str, receiver_id: str, expected_chain_id: str | None = None) -> tuple[int, int]:
    """Return protocol-derived transfer fee (yoctoNEAR) and current gas price."""
    protocol, price_result = await asyncio.gather(
        _rpc_at(client, url, "EXPERIMENTAL_protocol_config", {"finality": "final"}),
        _rpc_at(client, url, "gas_price", [None]),
    )
    if expected_chain_id and str(protocol.get("chain_id") or "") != str(expected_chain_id):
        raise RuntimeError("NEAR protocol configuration belongs to a different chain.")
    runtime = protocol.get("runtime_config") or {}
    costs = runtime.get("transaction_costs") or {}
    receipt = costs.get("action_receipt_creation_config") or {}
    actions = costs.get("action_creation_config") or {}
    transfer = actions.get("transfer_cost") or {}
    required = (
        receipt.get("send_not_sir"), receipt.get("execution"),
        transfer.get("send_not_sir"), transfer.get("execution"),
        price_result.get("gas_price"),
    )
    if any(value is None for value in required):
        raise RuntimeError("NEAR protocol configuration omitted transfer fee parameters.")
    receipt_send = int(receipt["send_not_sir"])
    receipt_exec = int(receipt["execution"])
    transfer_send = int(transfer["send_not_sir"])
    transfer_exec = int(transfer["execution"])
    gas_price = int(price_result["gas_price"])
    min_purchase_price = int(protocol.get("min_gas_purchase_price") or 0)
    if min(gas_price, receipt_send, receipt_exec, transfer_send, transfer_exec) <= 0:
        raise RuntimeError("NEAR protocol fee parameters are invalid.")
    # NEAR charges send costs at the current block gas price and prepays
    # execution costs at max(gas_price, min_gas_purchase_price).
    send_gas = receipt_send + transfer_send
    prepaid_gas = receipt_exec + transfer_exec
    receipt_gas_price = max(gas_price, min_purchase_price)
    fee_yocto = send_gas * gas_price + prepaid_gas * receipt_gas_price
    # A transfer to a new implicit account is expanded by the protocol into
    # CreateAccount + Transfer + AddFullAccessKey, plus account_creation_charge.
    if len(receiver_id) == 64 and all(ch in "0123456789abcdef" for ch in receiver_id.lower()):
        for cost_name in ("create_account_cost",):
            action_cost = actions.get(cost_name) or {}
            if action_cost.get("send_not_sir") is None or action_cost.get("execution") is None:
                raise RuntimeError("NEAR protocol configuration omitted implicit-account creation costs.")
            fee_yocto += int(action_cost["send_not_sir"]) * gas_price
            fee_yocto += int(action_cost["execution"]) * receipt_gas_price
        add_key = actions.get("add_key_cost") or {}
        full_access = add_key.get("full_access_cost") or {}
        if full_access.get("send_not_sir") is None or full_access.get("execution") is None:
            raise RuntimeError("NEAR protocol configuration omitted implicit-account access-key costs.")
        fee_yocto += int(full_access["send_not_sir"]) * gas_price
        fee_yocto += int(full_access["execution"]) * receipt_gas_price
        fee_yocto += int(protocol.get("account_creation_charge") or 0)
    return fee_yocto, gas_price


def _near_actual_fee(result: dict, fallback_gas_price: int) -> tuple[int, int]:
    """Sum final transaction and receipt token burns; never infer success from inclusion."""
    outcomes = [result.get("transaction_outcome") or {}]
    outcomes.extend(result.get("receipts_outcome") or [])
    total_tokens = 0
    all_tokens_present = bool(outcomes)
    total_gas = 0
    for item in outcomes:
        outcome = item.get("outcome") or {}
        total_gas += int(outcome.get("gas_burnt") or 0)
        raw_tokens = outcome.get("tokens_burnt")
        if raw_tokens is None:
            all_tokens_present = False
        else:
            total_tokens += int(raw_tokens)
    if all_tokens_present:
        return total_tokens, total_gas
    return total_gas * int(fallback_gas_price), total_gas


def _near_result_failure(result: dict) -> bool:
    status = result.get("status") or {}
    if isinstance(status, dict) and "Failure" in status:
        return True
    transaction_status = ((result.get("transaction_outcome") or {}).get("outcome") or {}).get("status") or {}
    if isinstance(transaction_status, dict) and "Failure" in transaction_status:
        return True
    for item in result.get("receipts_outcome") or []:
        outcome_status = ((item.get("outcome") or {}).get("status") or {})
        if isinstance(outcome_status, dict) and "Failure" in outcome_status:
            return True
    return str(result.get("final_execution_status") or "").upper() == "FAILURE"


class NearNativeGasAdapter:
    """NEAR Protocol transfer adapter with encrypted, restart-safe signing."""

    def _environment(self) -> str:
        return _near_environment()

    def validate_destination(self, destination: str) -> str:
        try:
            return validate_near_destination(destination)
        except Exception as exc:
            from .gas_networks import GasNetworkError
            raise GasNetworkError("Enter a valid NEAR account ID.") from exc

    async def _rpc(self, method: str, params, *, environment: str | None = None):
        url = _near_rpc_url(environment)
        async with httpx.AsyncClient(timeout=20.0) as client:
            return await _rpc_at(client, url, method, params)

    def _wallet(self, environment: str | None = None):
        try:
            return _near_wallet(environment)
        except Exception as exc:
            from .gas_networks import GasNetworkError
            raise GasNetworkError(str(exc)) from exc

    async def _identity(self, environment: str) -> str:
        result = await self._rpc("status", [], environment=environment)
        identity = str(result.get("chain_id") or "")
        expected = "mainnet" if environment == "mainnet" else "testnet"
        sync = result.get("sync_info") or {}
        height = sync.get("latest_block_height")
        if identity != expected or not str(height or "").isdigit() or int(height) <= 0:
            raise RuntimeError(f"NEAR RPC identity mismatch: expected {expected}.")
        return identity

    async def _assert_receiver_exists(self, receiver_id: str, environment: str) -> None:
        if len(receiver_id) == 64 and all(ch in "0123456789abcdef" for ch in receiver_id.lower()):
            return  # A NEAR implicit account can be created by a native transfer.
        try:
            await self._balance(receiver_id, environment)
        except Exception as exc:
            raise RuntimeError("The destination NEAR account does not exist or cannot be read.") from exc

    async def _balance(self, account_id: str, environment: str) -> int:
        result = await self._rpc(
            "query",
            {"request_type": "view_account", "finality": "final", "account_id": account_id},
            environment=environment,
        )
        amount = result.get("amount")
        if not isinstance(amount, str) or not amount.isdigit():
            raise RuntimeError("NEAR returned an invalid liquid account balance.")
        return int(amount)

    async def _signing_context(self, account_id: str, public_key: str, environment: str):
        access, status = await asyncio.gather(
            self._rpc("query", {
                "request_type": "view_access_key", "finality": "final",
                "account_id": account_id, "public_key": public_key,
            }, environment=environment),
            self._rpc("status", [], environment=environment),
        )
        permission = access.get("permission")
        if permission != "FullAccess":
            raise RuntimeError("The configured NEAR key is not a FullAccess key and cannot send native transfers.")
        nonce = access.get("nonce")
        sync = status.get("sync_info") or {}
        block_hash = str(sync.get("latest_block_hash") or "")
        height = sync.get("latest_block_height")
        if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
            raise RuntimeError("NEAR returned an invalid access-key nonce.")
        if len(_base58_decode(block_hash)) != 32:
            raise RuntimeError("NEAR returned an invalid recent block hash.")
        if not str(height or "").isdigit() or int(height) <= 0:
            raise RuntimeError("NEAR returned an invalid recent block height.")
        return nonce + 1, block_hash

    async def _fee_quote(self, receiver_id: str, environment: str):
        url = _near_rpc_url(environment)
        async with httpx.AsyncClient(timeout=20.0) as client:
            return await _near_protocol_fee(
                client, url, receiver_id,
                "testnet" if environment == "testnet" else "mainnet",
            )

    async def estimate_transfer(self, asset, destination, native_amount, market_price_usd, *, chain_id=None):
        from decimal import Decimal, ROUND_CEILING
        from .gas_networks import GasNetworkError, NativeTransferEstimate
        from .gas_networks import _readiness_stage
        symbol = str(asset or "").upper()
        if symbol != "NEAR":
            raise GasNetworkError("The NEAR adapter only supports native NEAR transfers.")
        target = self.validate_destination(destination)
        amount = Decimal(str(native_amount))
        price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
            raise GasNetworkError("The NEAR transfer amount or market price is invalid.")
        environment = self._environment()
        await _readiness_stage("NEAR", _near_db_id(environment), "quote")
        try:
            identity = await self._identity(environment)
            account_id, public_key, _ = self._wallet(environment)
            await self._signing_context(account_id, public_key, environment)
            await self._assert_receiver_exists(target, environment)
            if await self._identity(environment) != identity:
                raise RuntimeError("NEAR RPC network identity changed during quote preparation.")
            protocol_fee_yocto, _ = await self._fee_quote(target, environment)
            # 20% protocol-fee headroom; actual settlement returns the unused reserve.
            fee_yocto = (protocol_fee_yocto * 120 + 99) // 100
            amount_yocto = int((amount * YOCTO_PER_NEAR).to_integral_value(rounding=ROUND_CEILING))
            balance = await self._balance(account_id, environment)
        except Exception as exc:
            raise GasNetworkError(f"Could not prepare the NEAR {environment} quote. {type(exc).__name__}: {str(exc)[:160]}") from exc
        fee_native = Decimal(fee_yocto) / Decimal(YOCTO_PER_NEAR)
        if balance < amount_yocto + fee_yocto:
            raise GasNetworkError("The NEAR Gas hot wallet does not have enough liquid funds for this transfer and protocol fee.")
        await _near_readiness_reserve(balance, amount_yocto, fee_yocto, environment)
        fee_usd = (fee_native * price).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
        # NEAR fees are protocol-priced, not EVM gasLimit * gasPrice. Keep
        # the generic EVM-only quote fields at zero; fee data lives in native_network_fee.
        return NativeTransferEstimate(
            asset="NEAR",
            network=f"NEAR {'Testnet' if environment == 'testnet' else 'Mainnet'}",
            chain_id=_near_db_id(environment),
            explorer_url=NEAR_EXPLORER,
            wallet_address=account_id,
            destination_address=target,
            gas_limit=0,
            max_fee_per_gas=0,
            network_fee_native=fee_native,
            network_fee_usd=fee_usd,
        )

    @staticmethod
    def _encrypt_payload(payload: dict) -> str:
        import json
        from .gas_networks import _fernet
        try:
            return _fernet().encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode("utf-8")
        except Exception as exc:
            from .gas_networks import GasNetworkError
            raise GasNetworkError("Could not securely prepare the signed NEAR transaction.") from exc

    @staticmethod
    def _decrypt_payload(encrypted: str) -> dict:
        import json
        from .gas_networks import _fernet
        from cryptography.fernet import InvalidToken
        from .gas_networks import GasNetworkError
        try:
            value = json.loads(_fernet().decrypt(str(encrypted).encode()).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("invalid signed payload")
            return value
        except (InvalidToken, ValueError, TypeError, UnicodeDecodeError) as exc:
            raise GasNetworkError("The saved signed NEAR transaction could not be authenticated.") from exc

    async def _final_status(self, tx_hash: str, signer_id: str, environment: str):
        try:
            return await self._rpc("tx_status", {
                "tx_hash": tx_hash, "sender_account_id": signer_id, "wait_until": "FINAL",
            }, environment=environment)
        except Exception as first:
            # Older nearcore versions expose the same method under its experimental name.
            try:
                return await self._rpc("EXPERIMENTAL_tx_status", {
                    "tx_hash": tx_hash, "sender_account_id": signer_id, "wait_until": "FINAL",
                }, environment=environment)
            except Exception as second:
                raise second from first

    def _verified_result(self, result: dict, tx_hash: str, signer_id: str, target: str, amount_yocto: int, fee_cap: int, gas_price: int, public_key: str = ""):
        from decimal import Decimal
        from .gas_networks import GasNetworkError, NativeTransferResult
        tx = result.get("transaction") or {}
        tx_outcome = result.get("transaction_outcome") or {}
        got_hash = str(tx.get("hash") or tx_outcome.get("id") or "")
        if got_hash != tx_hash or str(tx.get("signer_id") or "") != signer_id:
            raise GasNetworkError("The final NEAR transaction identity does not match the saved purchase.", manual_review=True)
        if str(tx.get("receiver_id") or "") != target:
            raise GasNetworkError("The final NEAR receiver does not match the saved purchase.", manual_review=True)
        if public_key and str(tx.get("public_key") or "") != public_key:
            raise GasNetworkError("The final NEAR signer key does not match the encrypted wallet.", manual_review=True)
        actions = tx.get("actions") or []
        if len(actions) != 1 or "Transfer" not in actions[0]:
            raise GasNetworkError("The final NEAR transaction is not the expected single Transfer action.", manual_review=True)
        deposit = int((actions[0].get("Transfer") or {}).get("deposit") or 0)
        if deposit != int(amount_yocto):
            raise GasNetworkError("The final NEAR transfer amount does not match the saved purchase.", manual_review=True)
        if str(result.get("final_execution_status") or "").upper() != "FINAL":
            raise GasNetworkError("The NEAR transaction has not reached final execution. Its reservation remains held.")
        burned, gas_used = _near_actual_fee(result, gas_price)
        fee_native = Decimal(burned) / Decimal(YOCTO_PER_NEAR)
        if _near_result_failure(result):
            raise GasNetworkError(
                "The NEAR transaction failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=fee_native,
            )
        if burned > int(fee_cap):
            raise GasNetworkError("The final NEAR protocol fee exceeded the reserved quote; manual reconciliation is required.", manual_review=True)
        return NativeTransferResult(
            tx_hash=tx_hash,
            explorer_url=NEAR_EXPLORER + tx_hash,
            gas_used=gas_used,
            effective_gas_price=int(gas_price),
            network_fee_native=fee_native,
        )

    async def broadcast_transfer(self, asset, destination, native_amount, estimate, *, persist_before_broadcast):
        from decimal import Decimal
        from .gas_networks import GasNetworkError
        from .gas_networks import _readiness_stage
        target = self.validate_destination(destination)
        if str(asset).upper() != "NEAR" or target != estimate.destination_address or int(estimate.chain_id) != _near_db_id(self._environment()):
            raise GasNetworkError("The saved NEAR Gas quote does not match the requested transfer.")
        environment = self._environment()
        await _readiness_stage("NEAR", _near_db_id(environment), "broadcast")
        try:
            await self._identity(environment)
            signer_id, public_key, pair = self._wallet(environment)
            if signer_id != str(estimate.wallet_address):
                raise GasNetworkError("The NEAR Gas signer changed after this quote was created.")
            await self._assert_receiver_exists(target, environment)
            amount_yocto = int((Decimal(str(native_amount)) * YOCTO_PER_NEAR).to_integral_value(rounding=ROUND_CEILING))
            nonce, block_hash = await self._signing_context(signer_id, public_key, environment)
            protocol_fee, gas_price = await self._fee_quote(target, environment)
            live_fee = (protocol_fee * 120 + 99) // 100
            if live_fee > int(Decimal(str(estimate.network_fee_native)) * YOCTO_PER_NEAR):
                raise GasNetworkError("The live NEAR protocol fee rose above the saved quote. Request a new quote.")
            balance = await self._balance(signer_id, environment)
            if balance < amount_yocto + live_fee:
                raise GasNetworkError("The NEAR Gas hot-wallet balance no longer covers this transfer and fee.")
            await _near_readiness_reserve(balance, amount_yocto, live_fee, environment)
            signed = sign_transfer_transaction(
                private_key=pair.to_bytes().hex(), signer_id=signer_id, receiver_id=target,
                nonce=nonce, block_hash=block_hash, amount_yocto=amount_yocto,
            )
            payload = {
                "version": 1, "environment": environment, "signer_id": signer_id,
                "public_key": public_key, "receiver_id": target, "amount_yocto": str(amount_yocto),
                "nonce": nonce, "block_hash": block_hash, "signed_base64": signed.signed_base64,
                "transaction_hash": signed.transaction_hash, "gas_price": str(gas_price),
                "fee_cap_yocto": str(int(Decimal(str(estimate.network_fee_native)) * YOCTO_PER_NEAR)),
            }
            encrypted = self._encrypt_payload(payload)
            # Durable transaction identity + encrypted exact signed bytes are committed
            # before the first RPC submission; a retry can only resend these same bytes.
            await persist_before_broadcast(signed.transaction_hash, encrypted)
        except GasNetworkError:
            raise
        except Exception as exc:
            raise GasNetworkError(f"Could not sign the NEAR transfer safely. {type(exc).__name__}: {str(exc)[:140]}") from exc
        try:
            result = await self._rpc("send_tx", {
                "signed_tx_base64": signed.signed_base64, "wait_until": "FINAL",
            }, environment=environment)
        except Exception as exc:
            # RPC timeouts are ambiguous; never refund until final status proves failure.
            try:
                result = await self._final_status(signed.transaction_hash, signer_id, environment)
            except Exception:
                raise GasNetworkError("The NEAR broadcast result is uncertain. The reservation remains held while Noyra checks the saved transaction hash.") from exc
        return self._verified_result(
            result, signed.transaction_hash, signer_id, target, amount_yocto,
            int(payload["fee_cap_yocto"]), gas_price, public_key,
        )

    async def reconcile_saved_transfer(self, asset, destination, native_amount, tx_hash, encrypted_signed_tx, estimate):
        from decimal import Decimal
        from .gas_networks import GasNetworkError
        from .gas_networks import _readiness_stage
        target = self.validate_destination(destination)
        if str(asset).upper() != "NEAR" or target != estimate.destination_address:
            raise GasNetworkError("The saved NEAR transaction does not match its quote.")
        payload = self._decrypt_payload(encrypted_signed_tx)
        environment = str(payload.get("environment") or "")
        if environment not in {"mainnet", "testnet"}:
            raise GasNetworkError("The saved NEAR transaction has an invalid network environment.", manual_review=True)
        expected_network = "NEAR Testnet" if environment == "testnet" else "NEAR Mainnet"
        if str(estimate.network) != expected_network or int(estimate.chain_id) != _near_db_id(environment):
            raise GasNetworkError("The saved NEAR transaction belongs to a different network than its quote.", manual_review=True)
        signer_id = str(payload.get("signer_id") or "")
        amount_yocto = int(payload.get("amount_yocto") or 0)
        if signer_id != str(estimate.wallet_address) or target != str(payload.get("receiver_id") or ""):
            raise GasNetworkError("The saved NEAR transaction identity does not match its quote.", manual_review=True)
        if amount_yocto != int((Decimal(str(native_amount)) * YOCTO_PER_NEAR).to_integral_value(rounding=ROUND_CEILING)):
            raise GasNetworkError("The saved NEAR amount does not match its quote.", manual_review=True)
        if str(payload.get("transaction_hash") or "") != str(tx_hash):
            raise GasNetworkError("The saved NEAR transaction hash does not match its encrypted payload.", manual_review=True)
        signed_bytes = base64.b64decode(str(payload.get("signed_base64") or ""), validate=True)
        if len(signed_bytes) < 65 or _base58_encode(hashlib.sha256(signed_bytes[:-65]).digest()) != str(tx_hash):
            raise GasNetworkError("The saved NEAR signed transaction failed its hash check.", manual_review=True)
        try:
            result = await self._final_status(str(tx_hash), signer_id, environment)
        except Exception as status_exc:
            # If not found, rebroadcast only the exact signed bytes and only if
            # the access-key nonce has not advanced past the saved transaction.
            try:
                public_key = str(payload["public_key"])
                context = await self._signing_context(signer_id, public_key, environment)
                if int(context[0]) > int(payload["nonce"]):
                    raise GasNetworkError("The NEAR access-key nonce advanced but the saved transaction is not verifiable; manual reconciliation is required.", manual_review=True)
                if environment != self._environment():
                    raise GasNetworkError("The saved NEAR transaction is from a different active Gas mode. Its status was checked, but automatic rebroadcast is paused for safety.", manual_review=True)
                await _readiness_stage("NEAR", _near_db_id(environment), "rebroadcast")
                result = await self._rpc("send_tx", {
                    "signed_tx_base64": str(payload["signed_base64"]), "wait_until": "FINAL",
                }, environment=environment)
            except GasNetworkError:
                raise
            except Exception as exc:
                raise GasNetworkError("The saved NEAR transaction is not yet verifiable. Its reservation remains held.") from exc
        return self._verified_result(
            result, str(tx_hash), signer_id, target, amount_yocto,
            int(payload["fee_cap_yocto"]), int(payload["gas_price"]), str(payload.get("public_key") or ""),
        )

    def decrypt_saved_transaction(self, encrypted_signed_tx: str) -> bytes:
        payload = self._decrypt_payload(encrypted_signed_tx)
        return base64.b64decode(str(payload.get("signed_base64") or ""), validate=True)


near_native_gas_adapter = NearNativeGasAdapter()
