import inspect

from app import bot


def test_system_status_no_longer_depends_on_removed_diagnostics_bot():
    source = inspect.getsource(bot)

    assert hasattr(bot, "reply_admin_status")
    assert 'F.data == "reply_admin:status"' in source
    assert 'reply_admin:api_key:coingecko' in source
    assert 'COINGECKO_API_KEY' in source
    assert "X_DEV_DIAGNOSTICS_BOT_TOKEN" not in source
    assert "x_dev_diagnostics_runtime" not in source
    assert 'callback_data="reply_admin:xdev_token"' not in source


def test_system_status_exposes_neon_import_switch():
    source = inspect.getsource(bot)

    assert 'reply_admin:neon_migration_toggle' in source
    assert "NEON_CONFIG_MIGRATION_ENABLED" in source

def test_super_admin_worker_controls_are_neon_backed():
    source = inspect.getsource(bot)

    assert 'reply_admin:worker_controls' in source
    assert 'reply_admin:worker_toggle:' in source
    assert 'set_service_runtime_setting' in source
    assert 'NOYRA_WORKERS_ENABLED' in source
    assert 'GAS_RECONCILIATION_WORKER_ENABLED' in source
