from app.repository import _effective_daily_allowance


def test_admin_daily_allowance_keeps_admin_tier():
    assert _effective_daily_allowance(
        role="admin", subscription_allowance=500, whitelisted=True
    ) == 200


def test_whitelisted_user_gets_insider_allowance_without_subscription():
    assert _effective_daily_allowance(
        role="user", subscription_allowance=0, whitelisted=True
    ) == 500


def test_existing_subscriber_keeps_saved_allowance_until_rollover():
    assert _effective_daily_allowance(
        role="user", subscription_allowance=500, whitelisted=False
    ) == 500


def test_new_subscriber_gets_400_daily_credits():
    assert _effective_daily_allowance(
        role="user", subscription_allowance=400, whitelisted=False
    ) == 400


def test_custom_subscription_allowance_is_respected_and_capped():
    assert _effective_daily_allowance(
        role="user", subscription_allowance=750, whitelisted=False
    ) == 500
    assert _effective_daily_allowance(
        role="user", subscription_allowance=1500, whitelisted=False
    ) == 500


def test_regular_free_user_keeps_existing_daily_allowance():
    assert _effective_daily_allowance(
        role="user", subscription_allowance=0, whitelisted=False
    ) == 5
