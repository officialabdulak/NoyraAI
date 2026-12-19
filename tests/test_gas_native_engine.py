from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.gas_native_engine import NativeGasEngine, NativeTransferRequest
from app.gas_networks import GasNetworkError


class FakeAdapter:
    def __init__(self, *, persist=True):
        self.persist = persist
        self.broadcasted = False

    def validate_destination(self, destination):
        if not destination.startswith("test:"):
            raise GasNetworkError("bad destination")
        return destination

    async def estimate_transfer(self, asset, **kwargs):
        return SimpleNamespace(
            asset=asset,
            destination_address="test:receiver",
            network_fee_native=Decimal("0.01"),
        )

    async def broadcast_transfer(self, asset, *, persist_before_broadcast, **kwargs):
        if self.persist:
            await persist_before_broadcast("tx-id", "encrypted-payload")
        self.broadcasted = True
        return SimpleNamespace(tx_hash="ABC123", network_fee_native=Decimal("0.005"))

    async def reconcile_saved_transfer(self, asset, *args, **kwargs):
        return None


class NativeGasEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_asset_fails_closed(self):
        engine = NativeGasEngine()
        with self.assertRaises(GasNetworkError):
            engine.adapter_for("INJ")

    async def test_quote_validates_destination_and_asset(self):
        engine = NativeGasEngine({"NEAR": FakeAdapter()})
        quote = await engine.quote(
            NativeTransferRequest("NEAR", "test:receiver", Decimal("1"))
        )
        self.assertEqual(quote.asset, "NEAR")

    async def test_broadcast_requires_durable_persistence(self):
        adapter = FakeAdapter(persist=False)
        engine = NativeGasEngine({"NEAR": adapter})
        saved = []

        async def persist(tx_id, payload):
            saved.append((tx_id, payload))

        with self.assertRaises(GasNetworkError):
            await engine.execute(
                NativeTransferRequest("NEAR", "test:receiver", Decimal("1")),
                persist_before_broadcast=persist,
            )
        self.assertEqual(saved, [])
        self.assertTrue(adapter.broadcasted)

    async def test_broadcast_waits_for_persistence_callback(self):
        adapter = FakeAdapter()
        engine = NativeGasEngine({"NEAR": adapter})
        saved = []

        async def persist(tx_id, payload):
            saved.append((tx_id, payload))

        result = await engine.execute(
            NativeTransferRequest("NEAR", "test:receiver", Decimal("1")),
            persist_before_broadcast=persist,
        )
        self.assertEqual(saved, [("tx-id", "encrypted-payload")])
        self.assertEqual(result.tx_hash, "ABC123")

    async def test_duplicate_registration_is_rejected(self):
        engine = NativeGasEngine({"NEAR": FakeAdapter()})
        with self.assertRaises(ValueError):
            engine.register("near", FakeAdapter())


if __name__ == "__main__":
    unittest.main()
