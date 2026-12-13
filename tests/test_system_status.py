import inspect

from app import bot


def test_system_status_no_longer_depends_on_removed_diagnostics_bot():
    source = inspect.getsource(bot)

    assert hasattr(bot, "reply_admin_status")
    assert 'F.data == "reply_admin:status"' in source
    assert "X_DEV_DIAGNOSTICS_BOT_TOKEN" not in source
    assert "x_dev_diagnostics_runtime" not in source
    assert 'callback_data="reply_admin:xdev_token"' not in source
