from __future__ import annotations

"""Shared orchestration for chain-specific native Gas transaction adapters.

Chain adapters own address codecs, fee models, signing, RPC submission and
chain-specific finality checks. This module owns strict dispatch and the
cross-chain transaction lifecycle contract. It deliberately does not enable
broadcasting or provide network credentials.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Awaitable, Callable, Mapping, Protocol, runtime_checkable

from .gas_networks import GasNetworkError, NativeTransferEstimate, NativeTransferResult


PersistCallback = Callable[[str, str], Awaitable[None]]


@runtime_checkable
class NativeChainAdapter(Protocol):
    def validate_destination(self, destination: str) -> str: ...

    async def estimate_transfer(
        self, asset: str, *args: Any, **kwargs: Any
    ) -> NativeTransferEstimate: ...

    async def broadcast_transfer(
        self, asset: str, *args: Any, **kwargs: Any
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
    broadcast_args: tuple[Any, ...] = ()
    broadcast_kwargs: Mapping[str, Any] | None = None


class NativeGasEngine:
    """One fail-closed lifecycle shared by all registered chain adapters.

    Adapter implementations remain responsible for chain-specific validation,
    exact fee checks, signing, encrypted transaction persistence and on-chain
    finality. The engine refuses unknown assets and requires the adapter to
    invoke the persistence callback before returning a broadcast result.
    """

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

    def register(self, asset: str, adapter: NativeChainAdapter) -> None:
        key = self._asset(asset)
        if key in self._adapters:
            raise ValueError(f"A native Gas adapter is already registered for {key}.")
        for method in (
            "validate_destination",
            "estimate_transfer",
            "broadcast_transfer",
            "reconcile_saved_transfer",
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
        amount = Decimal(str(request.native_amount))
        if not amount.is_finite() or amount <= 0:
            raise GasNetworkError("The native transfer amount must be greater than zero.")
        estimate = await adapter.estimate_transfer(
            asset,
            *request.estimate_args,
            **dict(request.estimate_kwargs or {}),
        )
        if str(estimate.asset).upper() != asset:
            raise GasNetworkError("The network adapter returned a quote for another asset.", manual_review=True)
        if str(estimate.destination_address).strip() != destination:
            raise GasNetworkError("The network adapter returned a quote for another destination.", manual_review=True)
        if Decimal(str(estimate.network_fee_native)) < 0:
            raise GasNetworkError("The network adapter returned an invalid fee quote.", manual_review=True)
        return estimate

    async def execute(
        self,
        request: NativeTransferRequest,
        *,
        persist_before_broadcast: PersistCallback,
    ) -> NativeTransferResult:
        """Broadcast only through an adapter that durably saves signed bytes first.

        The callback must encrypt and commit the signed payload and deterministic
        transaction identifier to durable storage. It must not merely enqueue an
        in-memory task. The adapter must await it before calling its RPC submit.
        """
        if not callable(persist_before_broadcast):
            raise GasNetworkError("Durable transaction persistence is required before broadcast.")
        asset = self._asset(request.asset)
        adapter = self.adapter_for(asset)
        destination = adapter.validate_destination(request.destination)
        amount = Decimal(str(request.native_amount))
        if not amount.is_finite() or amount <= 0:
            raise GasNetworkError("The native transfer amount must be greater than zero.")

        persisted = False

        async def persist_once(tx_id: str, encrypted_payload: str) -> None:
            nonlocal persisted
            if persisted:
                raise GasNetworkError("The adapter attempted to persist a transaction more than once.", manual_review=True)
            if not str(tx_id or "").strip() or not str(encrypted_payload or "").strip():
                raise GasNetworkError("The signed transaction record is incomplete.")
            await persist_before_broadcast(str(tx_id), str(encrypted_payload))
            persisted = True

        result = await adapter.broadcast_transfer(
            asset,
            *request.broadcast_args,
            **{
                **dict(request.broadcast_kwargs or {}),
                "persist_before_broadcast": persist_once,
            },
        )
        if not persisted:
            raise GasNetworkError(
                "The adapter returned without confirming durable signed-transaction persistence. "
                "Do not retry automatically; reconcile the transaction first.",
                manual_review=True,
            )
        if not str(getattr(result, "tx_hash", "") or "").strip():
            raise GasNetworkError("The adapter returned no transaction hash.", manual_review=True)
        if Decimal(str(getattr(result, "network_fee_native", -1))) < 0:
            raise GasNetworkError("The adapter returned an invalid actual network fee.", manual_review=True)
        return result

    async def reconcile(
        self,
        asset: str,
        *args: Any,
        **kwargs: Any,
    ) -> NativeTransferResult | None:
        """Reconcile a previously persisted transfer; never create a new order."""
        return await self.adapter_for(asset).reconcile_saved_transfer(
            self._asset(asset), *args, **kwargs
        )
