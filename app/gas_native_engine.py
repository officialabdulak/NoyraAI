from __future__ import annotations

"""Shared, fail-closed orchestration for native Gas transactions.

The engine owns the critical ordering boundary: prepare/sign without network
submission, durably persist the signed transaction, then submit that exact
prepared transaction. Chain adapters never receive the persistence callback.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, Protocol, runtime_checkable

from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult


PersistCallback = Callable[[str, str], Awaitable[None]]


@dataclass(frozen=True)
class PreparedNativeTransfer:
    """Signed transaction ready for persistence, but not yet submitted.

    transaction_id must be deterministic (normally the locally computed tx
    hash/signature). encrypted_payload must contain the signed bytes encrypted
    with the application's wallet-storage key. adapter_data is in-memory
    chain-specific metadata required to submit this exact transaction.
    """

    transaction_id: str
    encrypted_payload: str
    adapter_data: Any


@runtime_checkable
class NativeChainAdapter(Protocol):
    def validate_destination(self, destination: str) -> str: ...

    async def estimate_transfer(
        self, asset: str, *args: Any, **kwargs: Any
    ) -> NativeTransferEstimate: ...

    async def prepare_transfer(
        self, asset: str, *args: Any, **kwargs: Any
    ) -> PreparedNativeTransfer: ...

    async def submit_prepared_transfer(
        self, asset: str, prepared: PreparedNativeTransfer, *args: Any, **kwargs: Any
    ) -> NativeTransferResult: ...

    async def reconcile_saved_transfer(
        self, asset: str, *args: Any, **kwargs: Any
    ) -> NativeTransferResult | None: ...


@dataclass(frozen=True)
class NativeTransferRequest:
    asset: str
    destination: str
    native_amount: Decimal
    estimate_args: tuple[Any, ...] = ()
    estimate_kwargs: Mapping[str, Any] | None = None
    prepare_args: tuple[Any, ...] = ()
    prepare_kwargs: Mapping[str, Any] | None = None
    submit_args: tuple[Any, ...] = ()
    submit_kwargs: Mapping[str, Any] | None = None


class NativeGasEngine:
    """Shared lifecycle with engine-enforced persist-before-submit ordering."""

    def __init__(self, adapters: Mapping[str, NativeChainAdapter] | None = None):
        self._adapters: dict[str, NativeChainAdapter] = {}
        for asset, adapter in (adapters or {}).items():
            self.register(asset, adapter)

    @staticmethod
    def _asset(asset: str) -> str:
        value = str(asset or "").strip().upper()
        if not value or len(value) > 16 or not value.isascii():
            raise GasNetworkError("A supported native Gas asset is required.")
        return value

    @staticmethod
    def _positive_amount(value: Any) -> Decimal:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise GasNetworkError("The native transfer amount is invalid.") from None
        if not amount.is_finite() or amount <= 0:
            raise GasNetworkError("The native transfer amount must be greater than zero.")
        return amount

    @staticmethod
    def _nonnegative_fee(value: Any, *, label: str) -> Decimal:
        try:
            fee = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise GasNetworkError(f"The adapter returned an invalid {label}.", manual_review=True) from None
        if not fee.is_finite() or fee < 0:
            raise GasNetworkError(f"The adapter returned an invalid {label}.", manual_review=True)
        return fee

    def register(self, asset: str, adapter: NativeChainAdapter) -> None:
        key = self._asset(asset)
        if key in self._adapters:
            raise ValueError(f"A native Gas adapter is already registered for {key}.")
        for method in (
            "validate_destination", "estimate_transfer", "prepare_transfer",
            "submit_prepared_transfer", "reconcile_saved_transfer",
        ):
            if not callable(getattr(adapter, method, None)):
                raise TypeError(f"The {key} adapter is missing {method}().")
        self._adapters[key] = adapter

    def adapter_for(self, asset: str) -> NativeChainAdapter:
        key = self._asset(asset)
        adapter = self._adapters.get(key)
        if adapter is None:
            raise GasNetworkError(f"Native Gas transfers are not enabled for {key}.")
        return adapter

    def supported_assets(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def validate_destination(self, asset: str, destination: str) -> str:
        return self.adapter_for(asset).validate_destination(destination)

    async def quote(self, request: NativeTransferRequest) -> NativeTransferEstimate:
        asset = self._asset(request.asset)
        adapter = self.adapter_for(asset)
        destination = adapter.validate_destination(request.destination)
        self._positive_amount(request.native_amount)
        estimate = await adapter.estimate_transfer(
            asset, destination, self._positive_amount(request.native_amount),
            *request.estimate_args, **dict(request.estimate_kwargs or {})
        )
        if str(estimate.asset).upper() != asset:
            raise GasNetworkError("The network adapter returned a quote for another asset.", manual_review=True)
        if str(estimate.destination_address).strip() != destination:
            raise GasNetworkError("The network adapter returned a quote for another destination.", manual_review=True)
        self._nonnegative_fee(estimate.network_fee_native, label="quoted network fee")
        return estimate

    async def execute(
        self,
        request: NativeTransferRequest,
        *,
        persist_before_broadcast: PersistCallback,
    ) -> NativeTransferResult:
        """Prepare, persist, then submit. Submission is unreachable on save failure."""
        if not callable(persist_before_broadcast):
            raise GasNetworkError("Durable transaction persistence is required before broadcast.")
        asset = self._asset(request.asset)
        adapter = self.adapter_for(asset)
        destination = adapter.validate_destination(request.destination)
        amount = self._positive_amount(request.native_amount)

        prepared = await adapter.prepare_transfer(
            asset, destination, amount,
            *request.prepare_args,
            **dict(request.prepare_kwargs or {}),
        )
        if not isinstance(prepared, PreparedNativeTransfer):
            raise GasNetworkError("The adapter did not return a prepared signed transaction.", manual_review=True)
        tx_id = str(prepared.transaction_id or "").strip()
        encrypted_payload = str(prepared.encrypted_payload or "").strip()
        if not tx_id or not encrypted_payload:
            raise GasNetworkError("The prepared signed transaction record is incomplete.", manual_review=True)

        # This awaited durable commit is the mandatory gate. The adapter has no
        # callback and cannot submit until this call has completed successfully.
        await persist_before_broadcast(tx_id, encrypted_payload)

        result = await adapter.submit_prepared_transfer(
            asset,
            prepared,
            *request.submit_args,
            **dict(request.submit_kwargs or {}),
        )
        result_hash = str(getattr(result, "tx_hash", "") or "").strip()
        if not result_hash:
            raise GasNetworkError("The adapter returned no transaction hash.", manual_review=True)
        if result_hash.lower() != tx_id.lower():
            raise GasNetworkError(
                "The submitted transaction hash does not match the persisted signed transaction.",
                manual_review=True,
            )
        self._nonnegative_fee(getattr(result, "network_fee_native", None), label="actual network fee")
        return result

    async def reconcile(
        self, asset: str, *args: Any, **kwargs: Any
    ) -> NativeTransferResult | None:
        """Reconcile a persisted transfer; never create a new order."""
        return await self.adapter_for(asset).reconcile_saved_transfer(
            self._asset(asset), *args, **kwargs
        )
