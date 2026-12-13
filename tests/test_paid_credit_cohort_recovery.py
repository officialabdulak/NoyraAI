from pathlib import Path


def test_paid_credit_recovery_uses_all_user_payment_and_admin_grant_evidence():
    db_sql = Path("app/db.py").read_text()

    # The startup reconciliation runs against each wallet row, not a hardcoded
    # user ID, and includes historical verified payment evidence plus explicit
    # Super Admin P•C grants even when the old snapshot was missing/inaccurate.
    assert "UPDATE credit_accounts ca" in db_sql
    assert "WHERE ca.telegram_id IS NOT NULL" in db_sql
    assert "FROM payments p" in db_sql
    assert "p.telegram_id=ca.telegram_id" in db_sql
    assert "p.credited_credits" in db_sql
    assert "cl.metadata->>'source'='admin_purchase'" in db_sql
    assert "paid_after FROM credit_pool_migration_audit a" in db_sql
    assert "paid_before FROM credit_pool_migration_audit a" not in db_sql


def test_live_paid_balance_reconciliation_uses_post_migration_paid_baseline():
    repository_sql = Path("app/repository.py").read_text()
    start = repository_sql.index("async def _reconcile_purchased_balance")
    end = repository_sql.index("async def get_credit_balances", start)
    reconcile_sql = repository_sql[start:end]

    assert "a.paid_after" in reconcile_sql
    assert "a.paid_before" not in reconcile_sql
    assert "cl.metadata->>'source'='admin_purchase'" in reconcile_sql
    assert "admin_gift" not in reconcile_sql

    # Super Admin account overviews must use the same post-migration baseline.
    assert "paid_before FROM credit_pool_migration_audit" not in repository_sql
    assert repository_sql.count("paid_after FROM credit_pool_migration_audit") >= 2


def test_cohort_recovery_never_changes_total_wallet_balance_or_ledger():
    db_sql = Path("app/db.py").read_text()
    start = db_sql.index("-- Cohort-wide paid-credit recovery")
    end = db_sql.index("-- giftable_balance is a subset of P•C", start)
    recovery_sql = db_sql[start:end]

    assert "SET purchased_balance" in recovery_sql
    assert "SET balance=" not in recovery_sql
    assert "INSERT INTO credit_ledger" not in recovery_sql
    assert "UPDATE credit_ledger" not in recovery_sql
