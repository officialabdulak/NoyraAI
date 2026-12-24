from pathlib import Path


def test_paid_credit_recovery_uses_all_user_payment_and_admin_grant_evidence():
    db_sql = Path("app/db.py").read_text()

    # The startup reconciliation runs against each wallet row, not a hardcoded
    # user ID, and includes historical verified payment evidence plus explicit
    # Super Admin P•C grants even when the old snapshot was missing/inaccurate.
    assert "UPDATE credit_accounts ca" in db_sql
    assert "FROM credit_accounts ca" in db_sql
    assert "LEFT JOIN credit_pool_migration_audit a ON a.telegram_id=ca.telegram_id" in db_sql
    assert "FROM payments p" in db_sql
    assert "p.telegram_id=ca.telegram_id" in db_sql
    assert "p.credited_credits" in db_sql
    assert "cl.metadata->>'source'='admin_purchase'" in db_sql
    start = db_sql.index("-- Cohort-wide paid-credit recovery")
    end = db_sql.index("-- giftable_balance is a subset of P•C", start)
    recovery_sql = db_sql[start:end]
    assert "COALESCE(a.paid_after,0)" in recovery_sql
    assert "a.paid_before" not in recovery_sql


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
    assert "paid_after FROM credit_pool_migration_audit" in repository_sql


def test_cohort_recovery_never_changes_total_wallet_balance_or_ledger():
    db_sql = Path("app/db.py").read_text()
    start = db_sql.index("-- Cohort-wide paid-credit recovery")
    end = db_sql.index("-- giftable_balance is a subset of P•C", start)
    recovery_sql = db_sql[start:end]

    assert "SET purchased_balance" in recovery_sql
    assert "SET balance=" not in recovery_sql
    assert "INSERT INTO credit_ledger" not in recovery_sql
    assert "UPDATE credit_ledger" not in recovery_sql


def test_super_admin_credit_overview_uses_reconciled_wallet_paid_balance():
    repository_sql = Path("app/repository.py").read_text()
    # Python uses the last definition when the repository module contains
    # historical duplicate definitions. Assert against the active one.
    start = repository_sql.rindex("async def get_super_admin_credit_overview")
    end = repository_sql.index("\n\nasync def get_referral_stats", start)
    overview_sql = repository_sql[start:end]

    # purchased_balance is reconciled from payment records and the full ledger
    # during DB initialization. Rebuilding it from only post-migration ledger
    # rows loses legacy purchases and mislabels P•C as G•C.
    assert "COALESCE(c.purchased_balance,0)" in overview_sql
    assert "paid_pool AS" not in overview_sql
    assert "pp.paid" not in overview_sql


def test_startup_paid_credit_recovery_rebuilds_remaining_paid_pool_not_gross_paid_total():
    db_sql = Path("app/db.py").read_text()
    start = db_sql.index("-- Cohort-wide paid-credit recovery")
    end = db_sql.index("-- giftable_balance is a subset of P•C", start)
    recovery_sql = db_sql[start:end]

    # The stored derived balance must never be used as evidence for itself.
    assert "COALESCE(ca.purchased_balance,0)" not in recovery_sql
    # Mirrored payment records are fallback evidence, not additional credits.
    assert "GREATEST(pe.ledger_payment_credits,pe.external_payment_credits)" in recovery_sql
    # All paid spending is subtracted, including X Likes/X Boost debits.
    assert "AS paid_debit_delta" in recovery_sql
    assert "cl.metadata ? 'purchased_credits_used'" in recovery_sql
    assert "x_likes_refund" in recovery_sql
    # The repair may lower an overstated P•C classification.
    assert "SET purchased_balance = LEAST(" in recovery_sql
    assert "SET balance=" not in recovery_sql
    assert "INSERT INTO credit_ledger" not in recovery_sql


def test_live_paid_balance_reconciliation_locks_wallet_before_ledger_snapshot():
    repository_sql = Path("app/repository.py").read_text()
    start = repository_sql.index("async def _reconcile_purchased_balance")
    end = repository_sql.index("async def get_credit_balances", start)
    reconcile_sql = repository_sql[start:end]

    lock = reconcile_sql.index("FOR UPDATE")
    snapshot = reconcile_sql.index("paid_pool AS")
    assert lock < snapshot
    assert "x_likes_refund" in reconcile_sql



def test_super_admin_overview_reads_stored_pools_and_daily_repair_runs_in_background():
    repository_sql = Path("app/repository.py").read_text()
    main_sql = Path("app/main.py").read_text()
    start = repository_sql.rindex("async def get_super_admin_credit_overview")
    end = repository_sql.index("\n\nasync def get_referral_stats", start)
    overview_sql = repository_sql[start:end]

    # Opening the admin page must never claim or execute a cohort-wide repair.
    assert "super_admin_credit_overview_reconciled_utc" not in overview_sql
    assert "await _reconcile_purchased_balance" not in overview_sql
    assert "COALESCE(c.purchased_balance,0)" in overview_sql
    assert "GREATEST(w.wallet_balance-w.paid,0) AS bonus" in overview_sql

    # The ten-minute repair runs separately, with a cross-replica lock and
    # short per-wallet transactions; completion time is stored only after a full pass.
    worker_start = repository_sql.index("async def reconcile_credit_pools_daily")
    worker_end = repository_sql.index("async def get_credit_balances", worker_start)
    worker_sql = repository_sql[worker_start:worker_end]
    assert "credit_pool_reconciled_at_utc" in worker_sql
    assert "INTERVAL '10 minutes'" in worker_sql
    assert "pg_try_advisory_lock" in worker_sql
    assert "async with conn.transaction()" in worker_sql
    assert "LIMIT $2" in worker_sql
    assert "credit_pool_reconciliation_worker" in main_sql
    assert "await repository.reconcile_credit_pools_daily(batch_size=25)" in main_sql
    assert "await asyncio.sleep(600)" in main_sql


def test_x_boost_likes_and_bookmarks_do_not_double_deduct_purchased_balance():
    for module in ("app/likes.py", "app/bookmarks.py"):
        source = Path(module).read_text()
        reserve_start = source.index("async def reserve_order")
        reserve_end = source.index("\n\nasync def ", reserve_start + 1)
        reserve_sql = source[reserve_start:reserve_end]

        # The ledger trigger consumes purchased_credits_used. The reservation
        # must not also subtract purchased_balance directly.
        assert "purchased_credits_used" in reserve_sql
        assert "purchased_balance=GREATEST(0,purchased_balance-$2)" not in reserve_sql
        assert "balance=balance-$2" in reserve_sql
        assert "giftable_balance=GREATEST(0,giftable_balance-$3)" in reserve_sql



def test_credit_pool_background_reconciliation_runs_every_ten_minutes():
    repository_sql = Path("app/repository.py").read_text()
    main_sql = Path("app/main.py").read_text()
    start = repository_sql.index("async def reconcile_credit_pools_daily")
    end = repository_sql.index("async def get_credit_balances", start)
    worker_sql = repository_sql[start:end]

    # Reconciliation is throttled by a completion timestamp, not once per day.
    assert "credit_pool_reconciled_at_utc" in worker_sql
    assert "INTERVAL '10 minutes'" in worker_sql
    assert "NOW()::text" in worker_sql
    assert "credit_pool_reconciled_utc" not in worker_sql

    # Cross-replica locking and per-wallet transactions remain in place.
    assert "pg_try_advisory_lock" in worker_sql
    assert "async with conn.transaction()" in worker_sql
    assert "LIMIT $2" in worker_sql

    # The worker sleeps ten minutes between passes and never runs in page requests.
    assert "await repository.reconcile_credit_pools_daily(batch_size=25)" in main_sql
    assert "await asyncio.sleep(600)" in main_sql
    assert "await asyncio.sleep(60)" not in main_sql[
        main_sql.index("async def credit_pool_reconciliation_worker"):
        main_sql.index("async def purchase_alert_worker")
    ]
