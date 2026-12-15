from pathlib import Path


def test_all_x_boost_refunds_restore_purchased_credit_balance():
    db_source = (Path(__file__).parents[1] / "app" / "db.py").read_text()
    trigger_start = db_source.index("CREATE OR REPLACE FUNCTION maintain_purchased_credit_balance()")
    trigger_end = db_source.index("$pc$;", trigger_start)
    trigger = db_source[trigger_start:trigger_end]

    for refund_source in (
        "x_views_refund",
        "x_likes_refund",
        "x_repost_refund",
        "x_bookmarks_refund",
    ):
        assert refund_source in trigger
    assert r")\n           OR NEW.reference LIKE 'gift-claim:%' THEN" not in db_source
