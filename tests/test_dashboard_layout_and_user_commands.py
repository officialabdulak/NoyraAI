from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_user_dashboard_button_rows_are_grouped_as_requested():
    source = (ROOT / "app" / "bot.py").read_text()
    start = source.index("async def _creator_home_keyboard(")
    end = source.index("\n\ndef _subscription_tier_label", start)
    keyboard = source[start:end]

    assert 'text="𝕏 Boost", callback_data="xboost:open"' in keyboard
    assert 'text="Gas", callback_data="gas:open"' in keyboard
    assert 'text="My Credits", callback_data="credits:open"' in keyboard
    assert 'text="My Plans", callback_data="user_plans:open"' in keyboard

    revenue = keyboard.index('text="Revenue"')
    first_row = keyboard.index('text="𝕏 Boost"')
    gas = keyboard.index('text="Gas"')
    second_row = keyboard.index('text="My Credits"')
    plans = keyboard.index('text="My Plans"')
    assert revenue < first_row < gas < second_row < plans
    assert 'if is_super_admin:' in keyboard


def test_help_is_registered_and_sendvote_is_not_in_telegram_command_menu():
    main_source = (ROOT / "app" / "main.py").read_text()
    bot_source = (ROOT / "app" / "bot.py").read_text()
    command_start = main_source.index("async def _register_bot_commands_until_success")
    command_end = main_source.index("\n\nasync def ", command_start + 10)
    command_block = main_source[command_start:command_end]

    assert 'BotCommand(command="help"' in command_block
    assert 'BotCommand(command="sendvote"' not in command_block
    assert '@router.message(Command("help"))' in bot_source
    assert '@router.message(Command("sendvote"))' in (ROOT / "app" / "feature_vote.py").read_text()



def test_dashboard_uses_daily_free_label():
    source = (ROOT / "app" / "bot.py").read_text()
    start = source.index("async def _user_dashboard_text(")
    end = source.index("\n\n@router.callback_query", start)
    dashboard = source[start:end]

    assert '<b>Daily Free:</b>' in dashboard
    assert '<b>Daily allowance:</b>' not in dashboard

def test_x_comment_menu_shows_random_custom_orders_and_back():
    source = (ROOT / "app" / "bot.py").read_text()
    keyboard_start = source.index("def _x_comment_keyboard()")
    keyboard_end = source.index("\n\ndef _x_comment_quantity_keyboard", keyboard_start)
    keyboard = source[keyboard_start:keyboard_end]

    random_button = keyboard.index('text="Random", callback_data="xcomment:random"')
    custom_button = keyboard.index('text="Custom", callback_data="xcomment:custom"')
    orders_button = keyboard.index('text="My Orders", callback_data="xcomment:orders"')
    back_button = keyboard.index('text="← Back", callback_data="xboost:open"')
    assert random_button < custom_button < orders_button < back_button

    handler_start = source.index('@router.callback_query(F.data == "xboost:comment")')
    handler_end = source.index(chr(10) + chr(10) + "@router.callback_query", handler_start)
    handler = source[handler_start:handler_end]
    assert "What type of Comments do you want?" in handler
    assert "_x_comment_keyboard()" in handler
    assert "edit_text(" in handler

    assert 'text="With Noyra", callback_data="xcomment:method:noyra"' in source
    assert 'text="Write My Own", callback_data="xcomment:method:own"' in source
    assert 'text="Custom", callback_data=f"xcomment:custom_amount:{kind}"' in source
    assert 'text="← Back", callback_data="xboost:comment"' in source
    assert "async def x_comment_method_noyra" in source
    assert "async def x_comment_method_own" in source
    assert "generate_reply(" in source
    assert 'F.data.startswith("xcomment:quantity:")' in source
    assert 'F.data.startswith("xcomment:custom_amount:")' in source

    for callback in ("xcomment:random", "xcomment:custom", "xcomment:confirm", "xcomment:cancel"):
        assert f'F.data == "{callback}"' in source
    assert "async def _x_comment_capture_input" in source
    assert "await rss_client.add_comment_order(" in source


def test_rss_x_comment_service_lookup_is_available_in_super_admin_control():
    source = (ROOT / "app" / "bot.py").read_text()
    helper_start = source.index("def _rss_is_comment_service")
    helper_end = source.index("\n\ndef _rss_catalogue_diagnostic", helper_start)
    helper = source[helper_start:helper_end]
    assert "_rss_is_x_service(service)" in helper
    assert "comments?" in helper
    assert "replies?" in helper

    keyboard_start = source.index("def _rss_keyboard")
    keyboard_end = source.index('\n\n@router.callback_query(F.data == "rss:open")', keyboard_start)
    keyboard = source[keyboard_start:keyboard_end]
    assert 'text="X Comments Services", callback_data="rss:comments"' in keyboard

    handler_start = source.index('@router.callback_query(F.data == "rss:comments")')
    handler_end = source.index(chr(10) + chr(10) + "@router.callback_query", handler_start)
    handler = source[handler_start:handler_end]
    assert "_is_smm_super_admin(call.from_user.id)" in handler
    assert "rss_client.services()" in handler
    assert "_rss_is_comment_service(service)" in handler
    assert 'ID | Service | Rate | Min–Max' in handler
    assert 'service.get("service"' in handler
    assert 'format_rate(service.get("rate"))' in handler


def test_x_boost_buttons_use_requested_rows_and_keep_callbacks():
    source = (ROOT / "app" / "bot.py").read_text()
    keyboard_start = source.index("def _x_boost_keyboard()")
    keyboard_end = source.index(chr(10) + chr(10) + '@router.callback_query(F.data == "xboost:open")', keyboard_start)
    keyboard = source[keyboard_start:keyboard_end]

    premium = keyboard.index('text="𝕏 Premium", callback_data="xboost:premium"')
    repost = keyboard.index('text="𝕏 Repost", callback_data="xboost:repost"')
    bookmarks = keyboard.index('text="𝕏 Bookmarks", callback_data="xboost:bookmarks"')
    assert premium < repost < bookmarks
    assert 'text="𝕏 Followers"' not in keyboard
    assert keyboard.count("callback_data=") == 7

    handler_start = source.index('@router.callback_query(F.data == "xboost:premium")')
    handler_end = source.index(chr(10) + chr(10) + "@router.callback_query", handler_start)
    handler = source[handler_start:handler_end]
    assert "𝕏 Premium Subscription" in handler
    assert "Get your X Premium subscription for just $5." in handler
    assert "To get yours, contact @Oaaketh." in handler
    assert 'text="← X Boost", callback_data="xboost:open"' in handler
    assert 'text="My Dashboard", callback_data="user_dashboard:open"' in handler
