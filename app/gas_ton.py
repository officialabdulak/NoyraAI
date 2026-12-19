from __future__ import annotations

import asyncio
import base64
import binascii
from decimal import Decimal, ROUND_CEILING
from typing import Any, Callable, Awaitable

import httpx
from cryptography.fernet import Fernet, InvalidToken
from ton_core import Address, NetworkGlobalID, WalletV5Params, WorkchainID
from tonutils.clients import ToncenterClient
from tonutils.contracts import TONTransferBuilder, WalletV5R1

from .config import get_settings
from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult


NANO_TON = Decimal(10) ** 9
# A deliberately conservative quote reserve. Any unused portion is returned
# by the shared Gas purchase settlement path after the chain transaction is verified.
TON_NETWORK_FEE_RESERVE = Decimal("0.05")


class TonNativeGasAdapter:
    """Server-side TON native transfer adapter using TON Center API v2 (not Alchemy)."""

    def _network(self) -> dict[str, Any]:
        testnet = bool(get_settings().GAS_NATIVE_PURCHASES_TESTNET_ONLY)
        return {
            "network": "TON Testnet" if testnet else "TON Mainnet",
            "chain_id": -3 if testnet else -239,
            "base_url": (
                "https://testnet.toncenter.com/api/v2"
                if testnet else "https://toncenter.com/api/v2"
            ),
            "explorer": "https://tonviewer.com/transaction",
            "testnet": testnet,
        }

    def _mnemonics(self) -> list[str]:
        raw = str(get_settings().GAS_TON_WALLET_MNEMONIC or "").strip()
        words = raw.split()
        if len(words) != 24:
            raise GasNetworkError("The TON Gas hot wallet is not configured with a valid 24-word recovery phrase.")
        return words

    def _sdk_network(self):
        return (
            NetworkGlobalID.TESTNET
            if self._network()["testnet"]
            else NetworkGlobalID.MAINNET
        )

    def _wallet(self, client=None):
        """Derive only the Wallet V5R1 contract for the selected TON network."""
        try:
            sdk_client = client or ToncenterClient(network=self._sdk_network())
            wallet, _, _, _ = WalletV5R1.from_mnemonic(
                sdk_client,
                " ".join(self._mnemonics()),
                validate=True,
                workchain=WorkchainID.BASECHAIN,
            )
            return wallet
        except Exception as exc:
            raise GasNetworkError(
                f"Could not derive the TON Wallet V5R1 address ({type(exc).__name__})."
            ) from exc

    @staticmethod
    def _raw_address(address: str) -> str:
        try:
            return Address(str(address or "").strip()).to_str(is_user_friendly=False)
        except Exception as exc:
            raise GasNetworkError("Enter a valid TON wallet address.") from exc

    def validate_private_key(self, value: str) -> str:
        words = str(value or "").strip().split()
        if len(words) != 24:
            raise GasNetworkError("Send the 24-word TON recovery phrase.")
        try:
            raw = " ".join(words)
            # Setup always displays the canonical Mainnet address for comparison
            # with Tonkeeper, even while the purchase adapter is in testnet mode.
            sdk_client = ToncenterClient(network=NetworkGlobalID.MAINNET)
            wallet, _, _, _ = WalletV5R1.from_mnemonic(
                sdk_client,
                raw,
                validate=True,
                workchain=WorkchainID.BASECHAIN,
            )
            return wallet.address.to_str(is_bounceable=False)
        except Exception as exc:
            raise GasNetworkError(
                f"Could not validate the TON Wallet V5R1 derivation ({type(exc).__name__})."
            ) from exc

    def validate_destination(self, destination: str) -> str:
        try:
            address = Address(str(destination or "").strip())
            return address.to_str(is_bounceable=True)
        except Exception as exc:
            raise GasNetworkError("Enter a valid TON wallet address.") from exc

    def _fernet(self) -> Fernet:
        key = str(get_settings().WALLET_ENCRYPTION_KEY or "").strip()
        if not key:
            raise GasNetworkError("The wallet encryption key is not configured.")
        try:
            return Fernet(key.encode())
        except Exception as exc:
            raise GasNetworkError("The wallet encryption key is invalid.") from exc

    def decrypt_saved_transaction(self, encrypted: str) -> bytes:
        try:
            return self._fernet().decrypt(str(encrypted).encode("utf-8"))
        except (InvalidToken, ValueError, TypeError) as exc:
            raise GasNetworkError("The saved TON transaction could not be authenticated.") from exc

    async def _request(self, method: str, payload: dict[str, Any]) -> Any:
        network = self._network()
        api_key = str(get_settings().TONCENTER_API_KEY or "").strip()
        if not api_key or api_key == "0":
            raise GasNetworkError("The TON Center API key is not configured in Gas Wallet Settings.")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(25.0)) as client:
                response = await client.post(
                    f"{network['base_url']}/{method}",
                    json=payload,
                    headers={"X-API-Key": api_key, "accept": "application/json"},
                )
                response.raise_for_status()
                body = response.json()
        except Exception as exc:
            raise GasNetworkError(f"Could not reach TON Center for {network['network']}.") from exc
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            error = body.get("error", "TON Center returned an invalid response.") if isinstance(body, dict) else "TON Center returned an invalid response."
            raise GasNetworkError(f"TON Center {method} failed: {str(error)[:240]}")
        return body["result"]

    async def _wallet_info(self, address: str) -> dict[str, Any]:
        # getWalletInformation's generic "wallet" flag does not reliably
        # recognize Wallet V5R1. Read the account state/balance separately,
        # then prove wallet compatibility by successfully executing its
        # standard seqno get-method on TON Center.
        account = await self._request("getAddressInformation", {"address": address})
        if not isinstance(account, dict):
            raise GasNetworkError("TON Center returned invalid account information.")
        state = str(account.get("state") or account.get("account_state") or "").lower()
        if state != "active":
            raise GasNetworkError("The TON Gas hot wallet must be deployed and active before purchases can be enabled.")

        method = await self._request(
            "runGetMethod",
            {"address": address, "method": "seqno", "stack": []},
        )
        if not isinstance(method, dict) or int(method.get("exit_code", -1)) != 0:
            raise GasNetworkError("The configured TON address does not expose a valid wallet seqno method.")
        stack = method.get("stack")
        try:
            first = stack[0]
            if not isinstance(first, (list, tuple)) or len(first) < 2 or str(first[0]).lower() != "num":
                raise ValueError("invalid seqno stack value")
            raw_seqno = str(first[1]).strip()
            seqno = int(raw_seqno, 0) if raw_seqno.lower().startswith(("0x", "-0x")) else int(raw_seqno)
            balance = int(account["balance"])
            if seqno < 0 or balance < 0:
                raise ValueError("negative wallet data")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise GasNetworkError("TON Center did not return valid wallet sequence and balance data.") from exc
        return {"seqno": seqno, "balance": balance}

    @staticmethod
    def _message_hash_matches(left: Any, right: Any) -> bool:
        a, b = str(left or "").strip(), str(right or "").strip()
        if not a or not b:
            return False
        if a.lower() == b.lower():
            return True
        def variants(value: str) -> set[bytes]:
            found: set[bytes] = set()
            try:
                found.add(bytes.fromhex(value.removeprefix("0x")))
            except (ValueError, binascii.Error):
                pass
            for candidate in (value, value.replace("-", "+").replace("_", "/")):
                try:
                    found.add(base64.b64decode(candidate + "=" * (-len(candidate) % 4)))
                except Exception:
                    pass
            return found
        return bool(variants(a) & variants(b))

    async def _find_transaction(self, wallet_address: str, message_hash: str) -> dict[str, Any] | None:
        result = await self._request(
            "getTransactions", {"address": wallet_address, "limit": 20, "archival": True}
        )
        if not isinstance(result, list):
            raise GasNetworkError("TON Center returned invalid transaction history.")
        for transaction in result:
            incoming = (transaction or {}).get("in_msg") or {}
            if self._message_hash_matches(incoming.get("hash"), message_hash):
                return transaction
        return None

    def _verified_result(
        self,
        transaction: dict[str, Any],
        message_hash: str,
        estimate: NativeTransferEstimate,
        destination: str,
        native_amount: Decimal | int | str,
    ) -> NativeTransferResult:
        description = transaction.get("description") or {}
        try:
            total_fee = int(transaction.get("total_fees") or transaction.get("fee") or 0)
        except (TypeError, ValueError) as exc:
            raise GasNetworkError("TON transaction fee data is invalid.", manual_review=True) from exc
        fee_native = Decimal(total_fee) / NANO_TON
        if bool(description.get("aborted")):
            raise GasNetworkError(
                "The TON native transfer failed on-chain.",
                definitive_failure=True,
                actual_network_fee_native=fee_native,
            )
        expected = Address(destination).to_str(is_user_friendly=False)
        expected_nano = int(Decimal(str(native_amount)) * NANO_TON)
        outgoing = transaction.get("out_msgs") or []
        matched = False
        for message in outgoing:
            try:
                actual_destination = Address(str(message.get("destination") or "")).to_str(is_user_friendly=False)
                actual_value = int(message.get("value") or 0)
            except Exception:
                continue
            if actual_destination == expected and actual_value == expected_nano:
                matched = True
                break
        if not matched:
            raise GasNetworkError(
                "The confirmed TON transaction does not match the saved purchase destination and amount.",
                manual_review=True,
            )
        if fee_native > estimate.network_fee_native:
            raise GasNetworkError(
                "The confirmed TON network fee exceeded the reserved quote; manual reconciliation is required.",
                manual_review=True,
            )
        return NativeTransferResult(
            tx_hash=message_hash,
            explorer_url=estimate.explorer_url,
            gas_used=1,
            effective_gas_price=total_fee,
            network_fee_native=fee_native,
        )

    async def estimate_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        market_price_usd: Decimal | int | str,
    ) -> NativeTransferEstimate:
        if str(asset or "").strip().upper() != "TON":
            raise GasNetworkError("The TON adapter only supports TON.")
        target = self.validate_destination(destination)
        amount = Decimal(str(native_amount))
        price = Decimal(str(market_price_usd))
        if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
            raise GasNetworkError("The TON amount or market price is invalid.")
        network = self._network()
        wallet = self._wallet()
        wallet_address = wallet.address.to_str(is_bounceable=False)
        info = await self._wallet_info(wallet_address)
        amount_nano = int(amount * NANO_TON)
        fee_nano = int(TON_NETWORK_FEE_RESERVE * NANO_TON)
        if info["balance"] < amount_nano + fee_nano:
            raise GasNetworkError("The TON Gas hot wallet does not have enough TON for this transfer and network-fee reserve.")
        fee_usd = (TON_NETWORK_FEE_RESERVE * price).quantize(
            Decimal("0.00000001"), rounding=ROUND_CEILING
        )
        return NativeTransferEstimate(
            asset="TON",
            network=network["network"],
            chain_id=int(network["chain_id"]),
            explorer_url=str(network["explorer"]),
            wallet_address=wallet_address,
            destination_address=target,
            gas_limit=int(info["seqno"]),
            max_fee_per_gas=fee_nano,
            network_fee_native=TON_NETWORK_FEE_RESERVE,
            network_fee_usd=fee_usd,
        )

    async def broadcast_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        estimate: NativeTransferEstimate,
        *,
        persist_before_broadcast: Callable[[str, str], Awaitable[None]],
    ) -> NativeTransferResult:
        if str(asset or "").upper() != "TON" or estimate.asset != "TON":
            raise GasNetworkError("The saved quote is not a TON purchase.")
        if not self._network()["testnet"] and not bool(get_settings().GAS_MAINNET_BROADCAST_ENABLED):
            raise GasNetworkError(
                "Mainnet broadcasts are locked during Mainnet Testing Mode. No real transaction was sent."
            )
        target = self.validate_destination(destination)
        wallet = self._wallet()
        wallet_address = wallet.address.to_str(is_bounceable=False)
        if wallet_address != estimate.wallet_address:
            raise GasNetworkError("The TON hot wallet changed after this quote was created.")
        info = await self._wallet_info(wallet_address)
        if info["seqno"] != int(estimate.gas_limit):
            raise GasNetworkError("The TON wallet sequence changed after this quote. Request a new quote.")
        amount_nano = int(Decimal(str(native_amount)) * NANO_TON)
        if info["balance"] < amount_nano + int(estimate.max_fee_per_gas):
            raise GasNetworkError("The TON hot-wallet balance no longer covers this quote.")
        sdk_client = ToncenterClient(
            network=self._sdk_network(),
            api_key=str(get_settings().TONCENTER_API_KEY or "").strip(),
        )
        try:
            await sdk_client.connect()
            wallet = self._wallet(client=sdk_client)
            external_message = await wallet.build_external_message(
                [
                    TONTransferBuilder(
                        destination=Address(target),
                        amount=amount_nano,
                        send_mode=3,
                    )
                ],
                params=WalletV5Params(seqno=int(estimate.gas_limit)),
            )
            boc = external_message.as_b64
            message_hash = external_message.normalized_hash
            encrypted = self._fernet().encrypt(boc.encode("ascii")).decode("utf-8")
        except Exception as exc:
            raise GasNetworkError("Could not securely prepare the signed TON Wallet V5R1 transaction.") from exc
        finally:
            if sdk_client.connected:
                await sdk_client.close()

        # Persist the exact signed V5 external-message BoC before broadcast.
        message_hash = str(message_hash)
        await persist_before_broadcast(message_hash, encrypted)
        try:
            result = await self._request("sendBocReturnHash", {"boc": boc})
            returned_hash = str(result.get("hash") if isinstance(result, dict) else result)
            if not self._message_hash_matches(returned_hash, message_hash):
                raise GasNetworkError("TON Center returned an unexpected external-message hash.", manual_review=True)
        except GasNetworkError:
            # Network timeouts and duplicate broadcasts are ambiguous. Check the
            # persisted message before considering any refund.
            transaction = await self._find_transaction(wallet_address, message_hash)
            if transaction is None:
                raise GasNetworkError(
                    "The TON broadcast result is uncertain. The saved message remains under reconciliation."
                )
        transaction = await self._find_transaction(wallet_address, message_hash)
        if transaction is None:
            raise GasNetworkError(
                "The TON message was broadcast but is awaiting on-chain processing. The reservation remains held."
            )
        return self._verified_result(
            transaction, message_hash, estimate, target, native_amount
        )

    async def reconcile_saved_transfer(
        self,
        asset: str,
        destination: str,
        native_amount: Decimal | int | str,
        tx_hash: str,
        encrypted_signed_tx: str,
        estimate: NativeTransferEstimate,
    ) -> NativeTransferResult | None:
        if str(asset or "").upper() != "TON" or estimate.asset != "TON":
            raise GasNetworkError("The saved quote is not a TON purchase.")
        target = self.validate_destination(destination)
        wallet = self._wallet()
        wallet_address = wallet.address.to_str(is_bounceable=False)
        if wallet_address != estimate.wallet_address:
            raise GasNetworkError("The TON hot wallet changed after this quote was created.", manual_review=True)
        transaction = await self._find_transaction(wallet_address, tx_hash)
        if transaction is not None:
            return self._verified_result(transaction, tx_hash, estimate, target, native_amount)

        info = await self._wallet_info(wallet_address)
        if info["seqno"] > int(estimate.gas_limit):
            raise GasNetworkError(
                "The TON wallet sequence advanced but the saved message is not visible in recent history. Manual reconciliation is required.",
                manual_review=True,
            )
        if info["seqno"] < int(estimate.gas_limit):
            raise GasNetworkError("The TON wallet sequence is behind the saved quote. Manual reconciliation is required.", manual_review=True)
        boc_bytes = self.decrypt_saved_transaction(encrypted_signed_tx)
        try:
            # Saved payload is already base64-encoded BoC text; do not base64 it twice.
            boc = boc_bytes.decode("ascii")
            result = await self._request("sendBocReturnHash", {"boc": boc})
            returned_hash = str(result.get("hash") if isinstance(result, dict) else result)
            if not self._message_hash_matches(returned_hash, tx_hash):
                raise GasNetworkError("TON Center returned an unexpected hash for the saved transaction.", manual_review=True)
        except GasNetworkError:
            # A duplicate/already-known response is safe only because the exact
            # persisted signed BOC and hash are reused.
            transaction = await self._find_transaction(wallet_address, tx_hash)
            if transaction is None:
                raise
        return None


ton_native_gas_adapter = TonNativeGasAdapter()
