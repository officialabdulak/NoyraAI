from pathlib import Path


def test_paid_credit_reconciliation_keeps_pre_migration_audit_baseline():
    db_sql = Path("app/db.py").read_text()
    repository_sql = Path("app/repository.py").read_text()

    # The first pool migration snapshots purchased_balance before reclassifying.
    # Startup, wallet display, and X Views checkout must all use that immutable
    # baseline when legacy payment/admin-P•C ledger rows are incomplete.
    assert "paid_before FROM credit_pool_migration_audit WHERE telegram_id=ca.telegram_id" in db_sql
    assert repository_sql.count(
        "paid_before FROM credit_pool_migration_audit WHERE telegram_id=ca.telegram_id"
    ) >= 2


def test_migration_audit_snapshot_is_not_rewritten():
    db_sql = Path("app/db.py").read_text()
    assert "ON CONFLICT(telegram_id) DO NOTHING" in db_sql
    assert "paid_before" in db_sql
