from pathlib import Path


def test_wallet_reconciliation_view_excludes_daily_and_trial_allowances():
    migrations = Path("app/db.py").read_text()
    view_start = migrations.index("CREATE OR REPLACE VIEW credit_wallet_reconciliation")
    view_end = migrations.index(";", view_start)
    view_sql = migrations[view_start:view_end]

    assert "amount" in view_sql
    assert "entry_type = 'debit'" in view_sql
    assert "daily_credits_used" in view_sql
    assert "trial_credits_used" in view_sql
    assert "wallet_ledger_net" in view_sql
    assert "difference" in view_sql
    assert "reconciled" in view_sql


def test_wallet_reconciliation_reports_allowance_usage_separately():
    migrations = Path("app/db.py").read_text()
    view_start = migrations.index("CREATE OR REPLACE VIEW credit_wallet_reconciliation")
    view_end = migrations.index(";", view_start)
    view_sql = migrations[view_start:view_end]

    assert "AS daily_credits_used" in view_sql
    assert "AS trial_credits_used" in view_sql
    assert "ca.balance = COALESCE(lt.wallet_ledger_net, 0)" in view_sql
