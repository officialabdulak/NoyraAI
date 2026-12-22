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

def test_x_premium_is_available_from_boost_and_has_contact_navigation():
    source = (ROOT / "app" / "bot.py").read_text()
    start = source.index("def _x_boost_keyboard()")
    end = source.index("\n\n@router.callback_query", start)
    keyboard = source[start:end]

    premium = keyboard.index('text="𝕏 Premium", callback_data="xboost:premium"')
    views = keyboard.index('text="𝕏 Views", callback_data="xviews:open"')
    likes = keyboard.index('text="𝕏 Likes", callback_data="xboost:likes"')
    assert premium < views < likes

    handler_start = source.index('@router.callback_query(F.data == "xboost:premium")')
    handler_end = source.index("\n\nasync def _notify_bookmarks_manual_review", handler_start)
    handler = source[handler_start:handler_end]
    assert "Get 𝕏 Premium for $4" in handler
    assert 'Contact <a href=\\"https://t.me/Oaaketh\\">@Oaaketh</a> to get yours.' in handler
    assert 'text="Contact @Oaaketh"' not in handler
    assert 'url="https://t.me/Oaaketh"' not in handler
    assert 'callback_data="xboost:open"' in handler
    assert 'callback_data="user_dashboard:open"' in handler
