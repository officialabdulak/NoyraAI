from app.x_views_delivery import (
    _slow_drip_batch_interval_seconds,
    _slow_drip_batch_plan,
)


def test_one_thousand_views_over_two_hours_is_split_into_batches():
    plan = _slow_drip_batch_plan(1_000, 2 * 60 * 60)

    assert len(plan) == 4
    assert sum(plan) == 1_000
    assert all(batch >= 100 for batch in plan)
    assert _slow_drip_batch_interval_seconds(2 * 60 * 60, len(plan)) == 25 * 60


def test_minimum_quantity_does_not_create_invalid_tiny_batches():
    assert _slow_drip_batch_plan(100, 2 * 60 * 60) == [100]


def test_batch_plan_never_exceeds_total_or_batch_cap():
    plan = _slow_drip_batch_plan(20_000_000, 30 * 24 * 60 * 60)

    assert sum(plan) == 20_000_000
    assert len(plan) <= 480
    assert all(batch >= 100 for batch in plan)
