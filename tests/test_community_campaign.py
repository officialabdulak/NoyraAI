from app.community_campaign import _content_rejection, _engagement_reward


def test_regular_user_campaign_reward_tiers():
    assert _engagement_reward("user", 99, 100) == (500, 0, None)
    assert _engagement_reward("user", 120, 40) == (500, 0, None)
    assert _engagement_reward("user", 100, 50) == (1000, 0, None)
    assert _engagement_reward("user", 149, 79) == (1000, 0, None)
    assert _engagement_reward("user", 150, 80) == (1250, 0, None)
    assert _engagement_reward("user", 151, 81) == (1500, 0, None)


def test_admin_and_whitelisted_campaign_rewards():
    assert _engagement_reward("admin", 100, 50) == (0, 14, None)
    assert _engagement_reward("admin", 99, 50)[1] == 0
    assert _engagement_reward("whitelisted", 100, 50) == (0, 7, None)
    assert _engagement_reward("whitelisted", 100, 49)[1] == 0


def test_campaign_content_requires_substantive_noyra_post():
    assert _content_rejection("Noyra") is not None
    assert _content_rejection("A detailed post about a different tool with enough characters to pass.") is not None
    assert _content_rejection(
        "Noyra AI helps me write thoughtful replies while keeping my own voice and context."
    ) is None
