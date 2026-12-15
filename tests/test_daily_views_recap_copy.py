import inspect

from app import notifications


def test_daily_views_recap_wraps_the_entire_message_in_one_code_block():
    source = inspect.getsource(notifications._send_daily_views_recap)
    assert 'f"<code>𝕏 Views — Daily Recap · {recap_date}\\n\\n"' in source
    assert '"Here\'s your 𝕏 Views order activity for yesterday.\\n\\n"' in source
    assert 'f"Orders Placed: {orders:,} • Views Ordered: {views:,}\\n\\n"' in source
    assert '"Thanks for using Noyra AI.</code>"' in source
    assert "<b>" not in source


def test_daily_views_recap_catchup_is_limited_to_the_one_time_december_14_campaign():
    source = inspect.getsource(notifications._send_daily_views_recap_code_fix)
    assert 'period_key = "2026-12-14"' in source
    assert "'views_daily_recap_code_fix'" in source
    assert "account_status='active'" in source
    assert "FROM x_views_orders" in source
    assert "ON CONFLICT DO NOTHING RETURNING telegram_id" in source
    assert "DELETE FROM notification_deliveries" in source
