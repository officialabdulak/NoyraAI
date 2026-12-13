from pathlib import Path


def test_paid_credit_reconciliation_uses_post_migration_audit_baseline():
    db_sql = Path("app/db.py").read_text()
    repository_sql = Path("app/repository.py").read_text()

    # The migration records the correctly reclassified P•C amount in paid_after.
    # Startup, wallet display, and X Views checkout must use that post-migration
    # baseline so later G•C credits cannot be absorbed into P•C.
    assert "paid_after FROM credit_pool_migration_audit WHERE telegram_id=ca.telegram_id" in db_sql
    assert "paid_after FROM credit_pool_migration_audit" in repository_sql
    assert "paid_before FROM credit_pool_migration_audit" not in repository_sql


def test_migration_audit_snapshot_is_not_rewritten():
    db_sql = Path("app/db.py").read_text()
    assert "ON CONFLICT(telegram_id) DO NOTHING" in db_sql
    assert "paid_before" in db_sql
