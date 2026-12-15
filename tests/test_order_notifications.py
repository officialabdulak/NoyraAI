import inspect

from app import likes, repost, bookmarks


def test_boost_completion_alerts_always_send_separate_message_like_views():
    for module in (likes, repost, bookmarks):
        source = inspect.getsource(module._notify)
        assert "await _edit_original_order_message(bot, order, body)" in source
        assert "await bot.send_message(" in source
        assert "if not edited:" not in source
        assert "Order Completed" in source
        assert "<code>" in source


def test_boost_failure_and_refund_alerts_also_send_separate_messages():
    for module in (likes, repost, bookmarks):
        source = inspect.getsource(module._notify)
        assert "Order Failed" in source or "Refund Update" in source
        assert "failure_notified_at=NOW()" in source
        assert "await bot.send_message(" in source


def test_missed_alert_replay_is_limited_to_the_21_verified_historical_orders():
    from app.order_notification_replay import _REPLAY_TARGETS

    assert len(_REPLAY_TARGETS) == 21
    assert len({(service, order_id) for service, order_id, _ in _REPLAY_TARGETS}) == 21
    assert sum(service == "likes" and kind == "completed" for service, _, kind in _REPLAY_TARGETS) == 8
    assert sum(service == "repost" and kind == "completed" for service, _, kind in _REPLAY_TARGETS) == 1
    assert sum(service == "repost" and kind == "refunded" for service, _, kind in _REPLAY_TARGETS) == 3
    assert sum(service == "bookmarks" and kind == "completed" for service, _, kind in _REPLAY_TARGETS) == 9
