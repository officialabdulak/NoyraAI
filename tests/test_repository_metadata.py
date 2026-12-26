import json

from app.repository import _decode_json_object


def test_decode_json_object_accepts_asyncpg_jsonb_string():
    value = json.dumps({"daily_credits_used": 12, "purchased_credits_used": 3})

    assert _decode_json_object(value) == {
        "daily_credits_used": 12,
        "purchased_credits_used": 3,
    }


def test_decode_json_object_preserves_decoded_mapping():
    value = {"daily_credits_used": 5}

    assert _decode_json_object(value) is value


def test_decode_json_object_safely_handles_invalid_or_non_object_values():
    assert _decode_json_object("not-json") == {}
    assert _decode_json_object('["not", "an", "object"]') == {}
    assert _decode_json_object(None) == {}


def test_x_views_admin_analytics_counts_all_non_refunded_orders(monkeypatch):
    import asyncio

    from app import repository

    class FakePool:
        def __init__(self):
            self.fetchrow_queries = []
            self.fetch_queries = []

        async def fetchrow(self, query, *args):
            self.fetchrow_queries.append(query)
            if "WITH grant_totals" in query:
                return {"awarded": 100, "remaining": 10, "users_with_bonus": 2, "spent": 60, "expired": 30}
            if "FROM x_views_bonus_campaigns" in query:
                return {"campaigns": 2, "total_awarded_users": 8}
            return {
                "orders": 4, "views_ordered": 4000, "credits_charged": 40,
                "completed": 3, "failed_or_refunded": 1, "pending": 1, "buyers": 2,
            }

        async def fetch(self, query, *args):
            self.fetch_queries.append(query)
            return []

    fake_pool = FakePool()
    monkeypatch.setattr(repository, "pool", lambda: fake_pool)

    result = asyncio.run(repository.get_x_views_admin_analytics(limit=5, offset=0))

    summary_sql = fake_pool.fetchrow_queries[0]
    buyer_sql = fake_pool.fetch_queries[0]
    bonus_sql = next(query for query in fake_pool.fetchrow_queries if "WITH grant_totals" in query)

    assert "status NOT IN ('rejected','failed','refunded','cancelled','canceled')" in summary_sql
    assert "status IN ('completed','complete','success','successful','finished') AND NOT" in summary_sql
    assert "status IN ('submitting','pending','processing','checking','in_progress','in progress','partial','queued','awaiting') OR" in summary_sql
    assert "delivery_type='slow'" in summary_sql
    assert "delivery_state->>'remaining_views'" in summary_sql
    assert "WHERE o.status NOT IN ('rejected','failed','refunded','cancelled','canceled')" in buyer_sql
    assert "FILTER (WHERE status NOT IN ('rejected','failed','refunded','cancelled','canceled'))" in bonus_sql
    assert result["summary"]["orders"] == 4
    assert result["summary"]["completed"] == 3
    assert result["summary"]["pending"] == 1



def test_x_boost_service_admin_analytics_uses_only_supported_tables(monkeypatch):
    import asyncio
    import pytest
    from app import repository

    class FakePool:
        def __init__(self):
            self.fetchrow_queries = []
            self.fetch_queries = []

        async def fetchrow(self, query, *args):
            self.fetchrow_queries.append(query)
            return {
                "orders": 3, "quantity_ordered": 350, "credits_charged": 4200,
                "completed": 2, "failed_or_refunded": 1, "pending": 1, "buyers": 2,
            }

        async def fetch(self, query, *args):
            self.fetch_queries.append((query, args))
            return [{"telegram_id": 123, "display_name": "Buyer", "username": "buyer",
                     "orders": 2, "quantity": 300, "credits": 3600, "last_order": None}]

    fake_pool = FakePool()
    monkeypatch.setattr(repository, "pool", lambda: fake_pool)

    for service, table in (
        ("likes", "x_likes_orders"),
        ("repost", "x_repost_orders"),
        ("bookmarks", "x_bookmarks_orders"),
        ("comments", "x_comment_orders"),
    ):
        result = asyncio.run(repository.get_x_boost_service_admin_analytics(service, limit=5, offset=0))
        assert f"FROM {table}" in fake_pool.fetchrow_queries[-1]
        assert "provider_response->>'admin_marked_completed'" in fake_pool.fetchrow_queries[-1]
        assert "user_confirmed_external_order" in fake_pool.fetchrow_queries[-1]
        assert f"FROM {table} o" in fake_pool.fetch_queries[-1][0]
        assert result["summary"]["orders"] == 3
        assert result["buyers"][0]["telegram_id"] == 123

    with pytest.raises(ValueError):
        asyncio.run(repository.get_x_boost_service_admin_analytics("followers"))


def test_x_views_worker_order_scans_do_not_fetch_provider_response(monkeypatch):
    import asyncio

    from app import repository

    class FakePool:
        def __init__(self):
            self.queries = []

        async def fetch(self, query, *args):
            self.queries.append(query)
            return []

    fake_pool = FakePool()
    monkeypatch.setattr(repository, "pool", lambda: fake_pool)

    async def run_scans():
        await repository.list_owlet_quick_orders_for_rss_recovery()
        await repository.list_x_views_orders_needing_sync()
        await repository.list_active_slow_x_views_orders()

    asyncio.run(run_scans())

    assert len(fake_pool.queries) == 3
    for query in fake_pool.queries:
        assert "provider_response" not in query
