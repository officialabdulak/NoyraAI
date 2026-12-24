import inspect

from app import bot


def test_worker_controls_are_exposed_to_super_admin():
    source = inspect.getsource(bot)

    assert 'F.data == "reply_admin:worker_controls"' in source
    assert 'F.data.startswith("reply_admin:worker_toggle:")' in source
    assert "set_service_runtime_setting" in source
    assert "NOYRA_WORKERS_ENABLED" in source
    assert "GAS_RECONCILIATION_WORKER_ENABLED" in source
    assert "GAS_WORKER_ENABLED" in source
