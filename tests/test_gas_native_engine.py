from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.gas_native_engine import (
    NativeGasEngine, NativeTransferRequest, PreparedNativeTransfer,
)
from app.gas_networks import GasNetworkError


class FakeAdapter:
    def __init__(self):
        self.events = []
        self.submit_result_hash = "ABC123"

    def validate_destination(self, destination):
        if not destination.startswith("test:"):
            raise GasNetworkError("bad destination")
        return destination

    async def estimate_transfer(self, asset, destination, amount, **kwargs):
        return SimpleNamespace(
            asset=asset,
            destination_address=destination,
            network_fee_native=Decimal("0.01"),
        )

    async def prepare_transfer(self, asset, destination, amount, **kwargs):
        self.events.append("prepare")
        return PreparedNativeTransfer(
            transaction_id="ABC123",
            encrypted_payload="encrypted-payload",
            adapter_data={"signed": True},
        )

    async def submit_prepared_transfer(self, asset, prepared, **kwargs):
        self.events.append("submit")
        self.assert_prepared = prepared
        return SimpleNamespace(
            tx_hash=self.submit_result_hash,
            network_fee_native=Decimal("0.005"),
        )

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

    async def test_persistence_completes_before_submission(self):
        adapter = FakeAdapter()
        engine = NativeGasEngine({"NEAR": adapter})
        saved = []

        async def persist(tx_id, payload):
            saved.append((tx_id, payload))
            adapter.events.append("persist")

        result = await engine.execute(
            NativeTransferRequest("NEAR", "test:receiver", Decimal("1")),
            persist_before_broadcast=persist,
        )
        self.assertEqual(adapter.events, ["prepare", "persist", "submit"])
        self.assertEqual(saved, [("ABC123", "encrypted-payload")])
        self.assertEqual(result.tx_hash, "ABC123")

    async def test_submission_never_runs_if_persistence_fails(self):
        adapter = FakeAdapter()
        engine = NativeGasEngine({"NEAR": adapter})

        async def persist(tx_id, payload):
            raise RuntimeError("database unavailable")

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            await engine.execute(
                NativeTransferRequest("NEAR", "test:receiver", Decimal("1")),
                persist_before_broadcast=persist,
            )
        self.assertEqual(adapter.events, ["prepare"])

    async def test_submitted_hash_must_match_persisted_transaction(self):
        adapter = FakeAdapter()
        adapter.submit_result_hash = "DIFFERENT"
        engine = NativeGasEngine({"NEAR": adapter})

        async def persist(tx_id, payload):
            return None

        with self.assertRaises(GasNetworkError):
            await engine.execute(
                NativeTransferRequest("NEAR", "test:receiver", Decimal("1")),
                persist_before_broadcast=persist,
            )
        self.assertEqual(adapter.events, ["prepare", "submit"])

    async def test_duplicate_registration_is_rejected(self):
        engine = NativeGasEngine({"NEAR": FakeAdapter()})
        with self.assertRaises(ValueError):
            engine.register("near", FakeAdapter())


if __name__ == "__main__":
    unittest.main()
