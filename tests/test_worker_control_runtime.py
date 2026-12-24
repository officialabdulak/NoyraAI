import inspect

from app import workers


def test_secondary_workers_read_neon_worker_enable_switch():
    source = inspect.getsource(workers.run_workers)

    assert 'service_runtime.get("NOYRA_WORKERS_ENABLED", "true")' in source
    assert 'os.environ["NOYRA_WORKER_GROUP"] = "idle"' in source
    assert 'settings.GAS_RECONCILIATION_WORKER_ENABLED = False' in source
