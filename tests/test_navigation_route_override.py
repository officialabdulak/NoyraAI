from app import bot


def test_back_restoring_a_dynamic_parent_keeps_its_route():
    key = (123, 456)
    bot._navigation_current_route[key] = "reply_mode:open"

    bot._restore_navigation_route_pointer(key, "user_persona:open")

    assert bot._navigation_current_route[key] == "user_persona:open"


def test_back_restoring_a_static_parent_clears_the_stale_route():
    key = (123, 456)
    bot._navigation_current_route[key] = "reply_mode:open"

    bot._restore_navigation_route_pointer(key, None)

    assert key not in bot._navigation_current_route


def test_dashboard_fallback_becomes_the_active_parent_route():
    key = (123, 456)

    bot._restore_navigation_route_pointer(key, "user_dashboard:open")

    assert bot._navigation_current_route[key] == "user_dashboard:open"


def test_only_callbacks_that_redraw_the_same_screen_are_navigation_actions():
    assert bot._is_navigation_action_callback("reply_mode:set:basic")
    assert bot._is_navigation_action_callback("reply_admin:maintenance_toggle")
    assert bot._is_navigation_action_callback("reply_admin:payment_method_remove:7")
    assert bot._is_navigation_action_callback("reply_admin:sweep_retry:42")
    assert bot._is_navigation_action_callback("reply_admin:user_status:42:suspended")


def test_confirmation_and_pagination_callbacks_remain_navigation_steps():
    assert not bot._is_navigation_action_callback("review_timer:set:5")
    assert not bot._is_navigation_action_callback("reply_admin:payment_mode")
    assert not bot._is_navigation_action_callback("reply_admin:resume_generation")
    assert not bot._is_navigation_action_callback("super_report:credits:20")
    assert not bot._is_navigation_action_callback("reply_admin:user_usage:1")


def test_admin_resume_action_uses_a_safe_screen_route():
    assert bot._NAVIGATION_ROUTE_OVERRIDES["reply_admin:resume_generation"] == "user_dashboard:open"
    assert not bot._is_navigation_action_callback("reply_admin:resume_generation")
