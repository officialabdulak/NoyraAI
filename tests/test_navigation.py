import inspect

from app import bot, repository


def _back_button(markup):
    return markup.inline_keyboard[-1][0].callback_data


def test_shared_navigation_stack_and_global_back_handler_are_removed():
    source = inspect.getsource(bot)

    assert not hasattr(bot, "_navigation_history")
    assert not hasattr(bot, "_navigation_current_route")
    assert not hasattr(bot, "_navigation_history_middleware")
    assert not hasattr(bot, "navigation_back")
    assert 'callback_data="nav:back"' not in source
    assert 'F.data == "nav:back"' not in source


def test_each_reusable_screen_keyboard_declares_its_parent():
    assert _back_button(bot._back_to_admin_keyboard("reply_admin:status")) == "reply_admin:status"
    assert _back_button(bot._credits_purchase_keyboard()) == "user_dashboard:open"
    assert _back_button(bot._super_admin_report_keyboard("credits", 0, False, False)) == "super_admin:system"
    assert _back_button(bot._reply_mode_keyboard("ultra", "user")) == "user_persona:open"
    assert _back_button(bot._reply_style_keyboard("balanced")) == "reply_style:back"
    assert _back_button(bot._manage_admins_keyboard()) == "reply_admin:status"


def test_dashboard_labels_wallet_balance_as_total_credits():
    source = inspect.getsource(bot._user_dashboard_text)

    assert "<b>Total credits:</b>" in source
    assert "<b>Purchased credits:</b>" not in source
    assert "<b>Balance:</b>" not in source


def test_dashboard_callback_has_one_owner_and_payment_back_route_exists():
    source = inspect.getsource(bot)

    assert source.count('@router.callback_query(F.data == "user_dashboard:open")') == 1
    assert hasattr(bot, "credits_methods_back")
    assert 'F.data.startswith("credits:methods:")' in source


def test_start_and_admin_home_do_not_write_navigation_state():
    start_source = inspect.getsource(bot.start_command)
    admin_home_source = inspect.getsource(bot._render_admin_home)

    assert "_navigation_" not in start_source
    assert "_navigation_" not in admin_home_source


def test_admin_gift_and_broadcast_cancel_buttons_have_separate_handlers():
    source = inspect.getsource(bot)

    assert 'F.data == "reply_admin:gift_cancel"' in source
    assert 'F.data == "reply_admin:broadcast_cancel"' in source
    assert 'F.data.in_({"reply_admin:broadcast_cancel", "reply_admin:gift_cancel"})' not in source
    assert '"return_route": f"reply_admin:user:{target_id}"' in source
    assert '"return_route": f"reply_admin:credit_mode:{mode}"' in source



def test_super_admin_dashboard_has_standalone_revenue_button_and_route():
    source = inspect.getsource(bot)

    assert 'text="Revenue", callback_data="super_revenue:open"' in source
    assert 'F.data == "super_revenue:open"' in source
    assert "role_for(call.from_user.id) != \"super_admin\"" in source
    assert "status='paid'" in source
    assert "status='processed'" in source
    assert "p.status='swept'" in source
    assert "AS total_usd" in source
    assert "IN ('USDT','USDC','DAI')" in source
    assert "<b>Naira Revenue:</b>" in source
    assert "<b>Crypto Revenue:</b>" in source
    assert 'text="My Dashboard", callback_data="user_dashboard:open"' in source
    assert 'text="← Back", callback_data="super_admin:system"' in source
    assert '<b>Crypto Revenue:</b> USD' in source
    assert 'text="Buyers", callback_data="revenue:buyers"' in source
    assert 'text="Pay Methods", callback_data="revenue:paymethods"' in source


def test_super_admin_dd_flow_requires_explicit_paid_or_gift_pool_choice():
    source = inspect.getsource(bot)
    assert 'callback_data="reply_admin:adj_dd_pool:pc"' in source
    assert 'callback_data="reply_admin:adj_dd_pool:gc"' in source
    assert 'F.data.startswith("reply_admin:adj_dd_pool:")' in source
    assert 'mode in {"dd_pc", "dd_gc"}' in source
    assert 'credit_pool=selected_pool' in source



def test_runtime_admin_deduction_uses_selected_credit_pool():
    signature = inspect.signature(repository.deduct_admin_credits)
    source = inspect.getsource(repository.deduct_admin_credits)
    assert "credit_pool" in signature.parameters
    assert 'credit_pool not in {"pc", "gc"}' in source
    assert "purchased_balance" in source
    assert '"credit_pool":credit_pool' in source
    assert 'credit_pool == "pc"' in source
    assert 'credit_pool == "pc"' in source


def test_revenue_buyer_subscriber_and_payment_method_pages():
    source = inspect.getsource(bot)
    for route in ("revenue:buyers", "revenue:credit_buyers:", "revenue:buyer_search", "revenue:subscribers:", "revenue:subscribers:active", "revenue:subscribers:expired", "revenue:subscriber:", "revenue:paymethods", "revenue:paymethod:"):
        assert route in source
    assert "status='paid' AND purpose='credits'" in source
    assert "status='processed' AND credited_credits>0" in source
    assert "p.status='swept'" in source
    assert "user_subscriptions" in source
    assert "<code>" in source
    assert "Recent users who purchased credits." in source
    assert 'text="Search Buyer"' in source
    assert 'callback_data="revenue:buyer_search"' in source
    assert "Noyra ID:" in source
    assert "Complete Credit Purchase History" in source
    assert "repository.find_user_account(raw)" in source
    assert "ORDER BY at DESC\"\"\", uid)" in source
    record_page = source[source.index('async def _revenue_buyer_record_content'):source.index('@router.callback_query(F.data.startswith("revenue:credit_buyers:"))')]
    assert "page_size = 5" in record_page
    assert "page_rows = rows[page * page_size:(page + 1) * page_size]" in record_page
    assert 'text="← Previous"' in record_page
    assert 'text="Next →"' in record_page
    assert 'callback_data="super_revenue:open"' in record_page
    assert 'callback_data="revenue:credit_buyers:0"' in record_page
    assert 'text="← Credit Buyers"' not in record_page
    assert 'text="Buyers"' not in record_page
    assert 'F.data.startswith("revenue:buyer_record:")' in source
    assert '_, _, raw_uid, raw_page = str(call.data).split(":")' in source
    assert '_, _, _, raw_uid, raw_page = str(call.data).split(":")' not in source
    buyer_page = source[source.index('async def super_revenue_credit_buyers'):source.index('@router.callback_query(F.data == "revenue:buyer_search")')]
    assert 'body.append("")' in buyer_page
    assert 'text="Search Buyer"' in buyer_page
    assert 'text="Revenue"' in buyer_page
    assert 'text="← Back"' in buyer_page
    assert 'callback_data="revenue:buyers"' in buyer_page
    assert 'InlineKeyboardMarkup(inline_keyboard=buttons)' in buyer_page
    assert 'text="Buyers"' not in buyer_page

    subscriber_page = source[source.index('async def super_revenue_subscribers'):source.index('@router.callback_query(F.data.startswith("revenue:subscriber:"))')]
    assert 'text="Active"' in subscriber_page
    assert 'text="Expired"' in subscriber_page
    assert 'text="Revenue"' in subscriber_page
    assert 'text="← Back"' in subscriber_page
    assert 'callback_data="revenue:buyers"' in subscriber_page
    assert 'price_usd' in subscriber_page
    assert 'LIMIT 8' not in subscriber_page
    assert 'text="Next →"' not in subscriber_page
    assert 'text="← Previous"' not in subscriber_page


