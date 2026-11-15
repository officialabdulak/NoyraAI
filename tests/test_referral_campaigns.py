from app.referral_campaigns import build_referral_message


def test_referral_campaign_message_contains_personal_copyable_link_and_reward_terms():
    message = build_referral_message("NoyraBot", 123456, "user", "10", "500 credits")
    assert "<b>Invite friends. Earn rewards with Noyra AI.</b>" in message
    assert "<code>https://t.me/NoyraBot?start=ref_123456</code>" in message
    assert "50 credits and 5% of every successful credit purchase" in message
    assert "1,000 bonus credits" in message
    assert "Invite <b>10</b> friends and unlock an extra <b>500 credits</b>." in message
    assert "ads" not in message.lower()


def test_unconfigured_milestone_does_not_send_placeholder_text():
    message = build_referral_message("NoyraBot", 123456, "user")
    assert "[MILESTONE NUMBER]" not in message
    assert "[EXTRA BONUS]" not in message
    assert "<code>https://t.me/NoyraBot?start=ref_123456</code>" in message


def test_admin_referral_reward_matches_existing_admin_terms():
    message = build_referral_message("NoyraBot", 456, "admin")
    assert "1,000 bonus credits and 25% of every successful credit purchase" in message
