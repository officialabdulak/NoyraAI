import asyncio

from app import gas


def test_pending_broadcast_quotes_are_reconciled_after_short_poll_interval(monkeypatch):
    queries = []

    class FakePool:
        async def fetch(self, query, *args):
            queries.append(" ".join(query.split()))
            return []

    monkeypatch.setattr(gas, "pool", lambda: FakePool())

    result = asyncio.run(gas.GasService().claim_pending_purchase_quotes(10))

    assert result == []
    assert len(queries) == 1
    assert "status='broadcast' AND updated_at < NOW()-INTERVAL '30 seconds'" in queries[0]
    assert "reconcile_claimed_at < NOW()-INTERVAL '5 minutes'" in queries[0]
