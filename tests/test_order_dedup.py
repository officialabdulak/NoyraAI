import asyncio

import pytest

from app.order_dedup import (
    DuplicateActiveOrderError,
    normalize_x_post_url,
    reject_duplicate_active_order,
)


def test_normalize_x_post_url_uses_tweet_id_across_url_aliases():
    assert normalize_x_post_url(
        "https://twitter.com/SomeUser/status/123?s=20#reply"
    ) == "https://x.com/i/status/123"
    assert normalize_x_post_url(
        "https://x.com/i/web/status/123/"
    ) == "https://x.com/i/status/123"


class FakeConnection:
    def __init__(self, duplicate=None):
        self.duplicate = duplicate
        self.execute_calls = []
        self.fetchrow_calls = []

    async def execute(self, query, *args):
        self.execute_calls.append((query, args))

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        return self.duplicate


def test_duplicate_guard_uses_transaction_lock_and_blocks_active_order():
    conn = FakeConnection(duplicate={"id": "existing-order", "telegram_id": 456})

    with pytest.raises(DuplicateActiveOrderError) as error:
        asyncio.run(
            reject_duplicate_active_order(
                conn,
                service="likes",
                post_url="https://x.com/user/status/123",
            )
        )

    assert error.value.owner_telegram_id == 456

    assert "pg_advisory_xact_lock" in conn.execute_calls[0][0]
    query, args = conn.fetchrow_calls[0]
    assert "x_likes_orders" in query
    assert "lower(status) NOT IN" in query
    assert "completed" in query
    assert args[0] == "https://x.com/i/status/123"


def test_duplicate_guard_checks_remaining_views_and_uses_views_table():
    conn = FakeConnection(duplicate={"id": "existing-order", "telegram_id": 456})

    with pytest.raises(DuplicateActiveOrderError) as error:
        asyncio.run(
            reject_duplicate_active_order(
                conn,
                service="views",
                post_url="https://twitter.com/user/status/123",
            )
        )

    assert error.value.owner_telegram_id == 456

    query, args = conn.fetchrow_calls[0]
    assert "x_views_orders" in query
    assert "remaining_views" in query
    assert "provider_response->>'remains'" in query
    assert "lower(status) NOT IN" in query
    assert "completed" in query
    assert len(args) == 2


def test_duplicate_guard_rejects_unknown_service():
    with pytest.raises(ValueError):
        asyncio.run(
            reject_duplicate_active_order(
                FakeConnection(),
                service="unknown",
                post_url="https://x.com/user/status/123",
            )
        )
