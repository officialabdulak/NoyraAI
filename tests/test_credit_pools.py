from app.credit_pools import allocate_reply_spend, is_purchased_credit_source


def test_reply_spend_uses_daily_then_bonus_then_paid():
    allocation = allocate_reply_spend(
        amount=10,
        daily_remaining=4,
        wallet_balance=8,
        paid_balance=5,
        giftable_balance=4,
    )
    assert allocation == {
        "daily_credits_used": 4,
        "bonus_credits_used": 3,
        "purchased_credits_used": 3,
        "giftable_credits_used": 2,
        "wallet_credits_used": 6,
    }


def test_reply_spend_keeps_giftable_paid_credits_when_locked_paid_exists():
    allocation = allocate_reply_spend(
        amount=3,
        daily_remaining=0,
        wallet_balance=12,
        paid_balance=7,
        giftable_balance=2,
    )
    assert allocation["bonus_credits_used"] == 3
    assert allocation["purchased_credits_used"] == 0
    assert allocation["giftable_credits_used"] == 0


def test_reply_spend_uses_nontransferable_paid_before_giftable_paid():
    allocation = allocate_reply_spend(
        amount=6,
        daily_remaining=0,
        wallet_balance=10,
        paid_balance=7,
        giftable_balance=4,
    )
    assert allocation["bonus_credits_used"] == 3
    assert allocation["purchased_credits_used"] == 3
    assert allocation["giftable_credits_used"] == 0


def test_reply_spend_consumes_giftable_only_after_locked_paid_is_exhausted():
    allocation = allocate_reply_spend(
        amount=9,
        daily_remaining=0,
        wallet_balance=10,
        paid_balance=7,
        giftable_balance=4,
    )
    assert allocation["bonus_credits_used"] == 3
    assert allocation["purchased_credits_used"] == 6
    assert allocation["giftable_credits_used"] == 3


def test_reply_spend_refuses_when_all_reply_eligible_pools_are_insufficient():
    assert allocate_reply_spend(
        amount=11,
        daily_remaining=2,
        wallet_balance=8,
        paid_balance=5,
        giftable_balance=4,
    ) is None


def test_purchase_credit_bonus_is_50_percent_and_rounds_down():
    from app.credit_pools import calculate_purchase_bonus

    assert calculate_purchase_bonus(100) == 50
    assert calculate_purchase_bonus(101) == 50
    assert calculate_purchase_bonus(1) == 0
    assert calculate_purchase_bonus(0) == 0


def test_purchase_credit_bonus_supports_explicit_percentage():
    from app.credit_pools import calculate_purchase_bonus

    assert calculate_purchase_bonus(1000, 50) == 500
    assert calculate_purchase_bonus(1000, 25) == 250



def test_service_refunds_restore_the_purchased_credit_pool():
    for source in (
        "x_views_refund",
        "x_likes_refund",
        "x_repost_refund",
        "x_bookmarks_refund",
        "admin_purchase",
    ):
        assert is_purchased_credit_source("refund:example", source)


def test_admin_gifts_remain_bonus_credits_and_payments_remain_purchased():
    assert not is_purchased_credit_source("admin-gift:example", "admin_gift")
    assert is_purchased_credit_source("payment:example", "")
    assert is_purchased_credit_source("gift-claim:example", "")
    assert is_purchased_credit_source("gift-reverse:example", "")
