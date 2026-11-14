from app import bot


def test_admin_resume_action_uses_a_safe_screen_route():
    assert bot._NAVIGATION_ROUTE_OVERRIDES["reply_admin:resume_generation"] == "user_dashboard:open"
    assert not bot._is_navigation_action_callback("reply_admin:resume_generation")
