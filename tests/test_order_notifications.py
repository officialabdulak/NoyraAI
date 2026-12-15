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
