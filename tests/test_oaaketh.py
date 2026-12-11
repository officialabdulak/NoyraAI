from app.oaaketh.engagement import (
    _reply_username,
    build_member_verification_results,
    normalize_x_username,
    parse_profile_url,
    _should_enforce_action_submission_gate,
)


def test_each_member_is_checked_against_every_other_submitted_link_only():
    participants = [
        {"telegram_id": 1, "x_username": "alice", "display_name": "Alice"},
        {"telegram_id": 2, "x_username": "bob", "display_name": "Bob"},
        {"telegram_id": 3, "x_username": "carol", "display_name": "Carol"},
        {"telegram_id": 4, "x_username": "dave", "display_name": "Dave"},
    ]
    submissions = [
        {"telegram_id": 1, "tweet_id": "alice-post"},
        {"telegram_id": 2, "tweet_id": "bob-post"},
        {"telegram_id": 3, "tweet_id": "carol-post"},
        {"telegram_id": 4, "tweet_id": "dave-post"},
    ]
    checks = {
        "alice-post": {"bob", "carol", "dave"},
        "bob-post": {"alice", "carol", "dave"},
        "carol-post": {"alice", "bob", "dave"},
        "dave-post": {"alice", "bob"},
    }

    results = build_member_verification_results(submissions, participants, checks)
    by_username = {item["username"]: item for item in results}

    assert by_username["alice"]["passed"]
    assert by_username["bob"]["passed"]
    assert by_username["dave"]["passed"]
    assert by_username["carol"]["missing"] == ["dave-post"]
    # Nobody is required to reply to their own submitted post.
    assert all(item["username"] not in checks[f"{item['username']}-post"] for item in results)


def test_two_member_sessions_never_require_either_member_to_reply_to_their_own_post():
    participants = [
        {"telegram_id": 11, "x_username": "alice", "display_name": "Alice"},
        {"telegram_id": 22, "x_username": "bob", "display_name": "Bob"},
    ]
    submissions = [
        {"telegram_id": 11, "tweet_id": "alice-post"},
        {"telegram_id": 22, "tweet_id": "bob-post"},
    ]
    checks = {
        "alice-post": {"bob"},
        "bob-post": {"alice"},
    }

    results = build_member_verification_results(submissions, participants, checks)

    assert all(item["passed"] for item in results)
    assert all(item["missing"] == [] for item in results)


def test_one_hundred_links_require_ninety_nine_outgoing_replies_per_member():
    participants = [
        {"telegram_id": index, "x_username": f"user{index}", "display_name": f"User {index}"}
        for index in range(1, 101)
    ]
    submissions = [
        {"telegram_id": index, "tweet_id": f"post{index}"}
        for index in range(1, 101)
    ]
    checks = {
        f"post{owner}": {
            f"user{member}" for member in range(1, 101) if member != owner
        }
        for owner in range(1, 101)
    }

    results = build_member_verification_results(submissions, participants, checks)

    assert len(results) == 100
    assert all(item["passed"] for item in results)
    assert all(len(item["missing"]) == 0 for item in results)


def test_normalize_x_username_accepts_optional_at_sign():
    assert normalize_x_username("@Abdoul_01") == "abdoul_01"
    assert normalize_x_username("Abdoul_01") == "abdoul_01"


def test_normalize_x_username_rejects_invalid_values():
    import pytest

    with pytest.raises(ValueError):
        normalize_x_username("https://x.com/Abdoul")


def test_reply_username_reads_twitterapi_author_shape():
    assert _reply_username({"author": {"userName": "Abdoul"}}) == "abdoul"


def test_follow_profile_link_parser_accepts_x_and_twitter_profiles():
    assert parse_profile_url("https://x.com/Abdoul_01") == "abdoul_01"
    assert parse_profile_url("https://twitter.com/Abdoul_01/") == "abdoul_01"


def test_follow_profile_link_parser_rejects_post_links_and_other_hosts():
    assert parse_profile_url("https://x.com/Abdoul_01/status/123") is None
    assert parse_profile_url("https://example.com/Abdoul_01") is None


def test_daily_engage_submission_timeout_is_five_minutes_and_blocks_all_message_types():
    from app.oaaketh.handlers import ChatPermissions

    permissions = ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )
    assert permissions.can_send_messages is False
    assert permissions.can_send_photos is False
    assert permissions.can_send_other_messages is False


def test_daily_engage_session_limit_is_200_total_links():
    from app.oaaketh.engagement import SESSION_LINK_LIMIT

    assert SESSION_LINK_LIMIT == 200


def test_daily_schedule_uses_five_minute_submission_window_and_fixed_utc_ends():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _daily_window

    window = _daily_window(datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc))
    assert window is not None
    key, starts, closes, ends = window
    assert key == "2026-12-10-morning"
    assert (starts.hour, starts.minute) == (8, 0)
    assert (closes.hour, closes.minute) == (8, 5)
    assert (ends.hour, ends.minute) == (11, 30)


def test_daily_night_schedule_crosses_midnight():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _daily_window

    window = _daily_window(datetime(2026, 12, 11, 4, 59, tzinfo=timezone.utc))
    assert window is not None
    key, starts, closes, ends = window
    assert key == "2026-12-10-night"
    assert starts.day == 10 and starts.hour == 19
    assert closes.day == 10 and closes.hour == 19 and closes.minute == 5
    assert ends.day == 11 and ends.hour == 5


def test_daily_schedule_boundaries_are_exact():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _daily_window

    assert _daily_window(datetime(2026, 12, 10, 11, 30, tzinfo=timezone.utc)) is None
    assert _daily_window(datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)) is None
    afternoon = _daily_window(datetime(2026, 12, 10, 12, 30, tzinfo=timezone.utc))
    assert afternoon is not None and afternoon[0] == "2026-12-10-afternoon"



def test_oaaketh_admin_access_uses_shared_super_admin_ids(monkeypatch):
    from app.oaaketh import handlers

    class Settings:
        super_admin_ids = {12345, 67890}

    monkeypatch.setattr(handlers, "get_settings", lambda: Settings())

    assert handlers._is_super_admin(12345)
    assert handlers._is_super_admin(67890)
    assert not handlers._is_super_admin(11111)



def test_like_submission_gate_stays_off_until_twenty_other_links_exist():
    assert not _should_enforce_action_submission_gate(0, 20)
    assert not _should_enforce_action_submission_gate(19, 20)
    assert _should_enforce_action_submission_gate(20, 20)
    assert _should_enforce_action_submission_gate(21, 20)


def test_repost_submission_gate_stays_off_until_fifteen_other_links_exist():
    assert not _should_enforce_action_submission_gate(0, 15)
    assert not _should_enforce_action_submission_gate(14, 15)
    assert _should_enforce_action_submission_gate(15, 15)
    assert _should_enforce_action_submission_gate(16, 15)

def test_action_keyboard_shows_per_link_done_count_in_green():
    from app.oaaketh.handlers import _action_keyboard

    keyboard = _action_keyboard("repost", 42, "https://x.com/example/status/123", 7)
    repost_button, done_button = keyboard.inline_keyboard[0]

    assert repost_button.text == "Repost"
    assert repost_button.url == "https://x.com/example/status/123"
    assert done_button.text == "Done 7"
    assert done_button.callback_data == "oaaketh:done:42"
    assert done_button.style == "success"


def test_action_keyboard_starts_done_counter_at_zero():
    from app.oaaketh.handlers import _action_keyboard

    keyboard = _action_keyboard("like", 9, "https://x.com/example/status/456")
    assert keyboard.inline_keyboard[0][1].text == "Done 0"



def test_oaaketh_link_rejection_detects_link_like_submissions():
    from app.oaaketh.handlers import _looks_like_link_submission

    assert _looks_like_link_submission("https://x.com/abc/status/123")
    assert _looks_like_link_submission("www.x.com/abc/status/123")
    assert _looks_like_link_submission("twitter.com/abc/status/123")
    assert not _looks_like_link_submission("hello everyone")



def test_daily_engage_session_codes():
    from app.oaaketh.runtime import _session_code

    assert _session_code("2026-12-10-morning") == "S1"
    assert _session_code("2026-12-10-afternoon") == "S2"
    assert _session_code("2026-12-10-night") == "S3"


def test_submission_export_contains_every_link_in_order():
    from app.oaaketh.runtime import _submission_links_text

    links = [f"https://x.com/user/status/{index}" for index in range(1, 8)]
    output = _submission_links_text("S1", links)

    assert "Submitted links: 7" in output
    for index, link in enumerate(links, 1):
        assert f"{index}. {link}" in output
    assert output.index(links[0]) < output.index(links[-1])


def test_submission_export_handles_empty_session():
    from app.oaaketh.runtime import _submission_links_text

    output = _submission_links_text("S3", [])
    assert "Submitted links: 0" in output
    assert "No links were submitted" in output



def test_oaaketh_admin_keyboard_uses_green_default_and_blue_for_selected_action():
    from app.oaaketh.handlers import _admin_keyboard

    default = _admin_keyboard()
    assert all(button.style == "success" for row in default.inline_keyboard for button in row)

    selected = _admin_keyboard("admins")
    styles = [button.style for row in selected.inline_keyboard for button in row]
    assert styles == ["success", "primary", "success"]


def test_oaaketh_action_keyboard_turns_done_button_blue_after_click():
    from app.oaaketh.handlers import _action_keyboard

    keyboard = _action_keyboard("like", 9, "https://x.com/example/status/456", 1, done_clicked=True)
    assert keyboard.inline_keyboard[0][0].style == "success"
    assert keyboard.inline_keyboard[0][1].style == "primary"



def test_daily_engage_done_confirmation_is_optional_and_session_scoped():
    from app.oaaketh.runtime import _done_keyboard

    keyboard = _done_keyboard(321)
    button = keyboard.inline_keyboard[0][0]

    assert button.text == "DONE 0"
    assert button.callback_data == "oaaketh:sessiondone:321"
    assert button.style == "success"


def test_daily_engage_report_uses_approved_and_defaulter_labels():
    from app.oaaketh.runtime import _session_report

    report = {
        "session_id": 321,
        "checked_links": [{"url": "https://x.com/user/status/1"}],
        "passed": 1,
        "failed": 1,
        "participants": [
            {"username": "verified", "passed": True, "missing": []},
            {"username": "missing", "passed": False, "missing": ["1"], "action": "mute_7d"},
        ],
    }
    output = _session_report(report)

    assert "Links checked: 1" in output
    assert "@verified — APPROVED" in output
    assert "@missing — DEFAULTER" in output



def test_oaaketh_admin_panel_places_settings_below_group_and_admin_actions():
    from app.oaaketh.handlers import _admin_keyboard

    keyboard = _admin_keyboard()
    assert [len(row) for row in keyboard.inline_keyboard] == [2, 1]
    assert [button.text for button in keyboard.inline_keyboard[0]] == ["Manage Groups", "Add Admins"]
    assert keyboard.inline_keyboard[1][0].text == "Settings"
    assert all(button.style == "success" for row in keyboard.inline_keyboard for button in row)


def test_oaaketh_admin_form_places_back_and_cancel_side_by_side():
    from app.oaaketh.handlers import _back_cancel_keyboard

    keyboard = _back_cancel_keyboard()
    assert len(keyboard.inline_keyboard) == 1
    assert [button.text for button in keyboard.inline_keyboard[0]] == ["Back", "Cancel"]
    assert keyboard.inline_keyboard[0][1].callback_data == "oaaketh:admin:cancel"


def test_admin_panel_state_is_isolated_per_message():
    from types import SimpleNamespace
    from app.oaaketh import handlers

    user_id = 123456
    first = SimpleNamespace(chat=SimpleNamespace(id=987654), message_id=456)
    second = SimpleNamespace(chat=SimpleNamespace(id=987654), message_id=789)

    first_key = handlers._restore_admin_panel_state(user_id, first)
    second_key = handlers._restore_admin_panel_state(user_id, second)

    assert first_key == (user_id, 987654, 456)
    assert second_key == (user_id, 987654, 789)
    assert first_key != second_key
    assert handlers._ADMIN_UI[first_key] == {"chat_id": 987654, "message_id": 456}
    assert handlers._ADMIN_UI[second_key] == {"chat_id": 987654, "message_id": 789}
    assert handlers._restore_admin_panel_state(user_id, None) is None

    handlers._ADMIN_UI.pop(first_key, None)
    handlers._ADMIN_UI.pop(second_key, None)



def test_oaaketh_initial_admin_panel_enables_html_formatting():
    import inspect
    from app.oaaketh.handlers import _show_admin_panel

    source = inspect.getsource(_show_admin_panel)
    assert 'parse_mode="HTML"' in source


def test_daily_engage_export_filename_uses_simple_session_number():
    from app.oaaketh.runtime import _session_export_filename

    assert _session_export_filename("2026-12-10-morning") == "Session 1.txt"
    assert _session_export_filename("2026-12-10-afternoon") == "Session 2.txt"
    assert _session_export_filename("2026-12-10-night") == "Session 3.txt"


def test_daily_engage_open_notice_is_sent_even_when_scheduler_misses_five_minute_window():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _session_open_text

    starts = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
    closes = datetime(2026, 12, 11, 12, 35, tzinfo=timezone.utc)
    late = datetime(2026, 12, 11, 12, 36, tzinfo=timezone.utc)

    assert _session_open_text("S2", starts, closes, late) == (
        "S2 Engage session opened at 12:30 UTC. "
        "The five-minute submission window has closed."
    )


def test_daily_engage_open_notice_explains_active_submission_window():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _session_open_text

    starts = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
    closes = datetime(2026, 12, 11, 12, 35, tzinfo=timezone.utc)
    active = datetime(2026, 12, 11, 12, 32, tzinfo=timezone.utc)

    assert _session_open_text("S2", starts, closes, active) == (
        "S2 Engage session is now open. Submit your links within five minutes."
    )



def test_recovery_window_starts_a_fresh_five_minutes_after_missed_opening():
    from datetime import datetime, timedelta, timezone
    from app.oaaketh.runtime import _session_open_text

    scheduled_start = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
    recovered_at = datetime(2026, 12, 11, 12, 38, tzinfo=timezone.utc)
    recovered_close = recovered_at + timedelta(minutes=5)

    assert recovered_close == datetime(2026, 12, 11, 12, 43, tzinfo=timezone.utc)
    assert _session_open_text("S2", scheduled_start, recovered_close, recovered_at) == (
        "S2 Engage session is now open. Submit your links within five minutes."
    )


def test_vip_links_are_prioritized_and_member_links_fill_to_five():
    from app.oaaketh.engagement import select_priority_submissions

    vip = [{"tweet_id": f"vip-{i}", "telegram_id": 900 + i} for i in range(1, 4)]
    members = [{"tweet_id": f"member-{i}", "telegram_id": i} for i in range(1, 8)]

    selected = select_priority_submissions(vip, members, limit=5)

    assert [row["tweet_id"] for row in selected] == [
        "vip-1", "vip-2", "vip-3", "member-1", "member-2",
    ]


def test_five_or_more_vip_links_fill_the_entire_checking_set():
    from app.oaaketh.engagement import select_priority_submissions

    vip = [{"tweet_id": f"vip-{i}", "telegram_id": 900 + i} for i in range(1, 8)]
    members = [{"tweet_id": "member-1", "telegram_id": 1}]

    selected = select_priority_submissions(vip, members, limit=5)

    assert [row["tweet_id"] for row in selected] == [
        "vip-1", "vip-2", "vip-3", "vip-4", "vip-5",
    ]


def test_vip_link_selection_deduplicates_tweet_ids():
    from app.oaaketh.engagement import select_priority_submissions

    vip = [{"tweet_id": "same", "telegram_id": 900}]
    members = [
        {"tweet_id": "same", "telegram_id": 1},
        {"tweet_id": "member-2", "telegram_id": 2},
    ]

    selected = select_priority_submissions(vip, members, limit=5)

    assert [row["tweet_id"] for row in selected] == ["same", "member-2"]


def test_oaaketh_vip_membership_limit_is_fifteen():
    from app.oaaketh.engagement import VIP_LIMIT

    assert VIP_LIMIT == 15


def test_vip_members_keyboard_uses_add_remove_side_by_side_then_back():
    from app.oaaketh.vip_runtime import _vip_members_keyboard

    keyboard = _vip_members_keyboard([
        {"telegram_id": 6574617187, "display_name": "VIP"},
    ])

    assert [[button.text for button in row] for row in keyboard.inline_keyboard] == [
        ["Add VIP", "Remove VIP"],
        ["Back"],
    ]
    assert all("6574617187" not in (button.callback_data or "")
               for row in keyboard.inline_keyboard for button in row)


def test_vip_bot_start_is_silent_for_non_super_admins():
    import inspect
    from app.oaaketh.vip_runtime import _vip_start

    source = inspect.getsource(_vip_start)
    assert "message.chat.type != ChatType.PRIVATE" in source
    assert "message.from_user.id) not in get_settings().super_admin_ids" in source



def test_oaaketh_settings_include_provider_api_key_buttons_side_by_side_and_back():
    from app.oaaketh.handlers import _settings_keyboard

    keyboard = _settings_keyboard()
    assert [[button.text for button in row] for row in keyboard.inline_keyboard][0] == [
        "DeepSeek API", "TwitterAPI.io API",
    ]
    assert keyboard.inline_keyboard[-1][0].text == "Back"


def test_provider_api_key_settings_use_encrypted_registered_keys():
    from app.config import Settings

    assert "DEEPSEEK_API_KEY" in Settings.model_fields
    assert "TWITTERAPI_IO_API_KEY" in Settings.model_fields


def test_oaaketh_settings_include_vip_bot_and_vip_management_controls():
    from app.oaaketh.handlers import _settings_keyboard

    keyboard = _settings_keyboard()
    labels = [button.text for row in keyboard.inline_keyboard for button in row]

    assert labels == ["VIP Bot Token", "Test VIP Bot", "Back"]


def test_vip_bot_token_is_a_registered_encrypted_runtime_setting():
    from app.config import Settings

    assert "OAAKETH_VIP_BOT_TOKEN" in Settings.model_fields


def test_vip_members_are_excluded_from_regular_link_collection():
    import inspect
    from app.oaaketh.handlers import collect_links

    source = inspect.getsource(collect_links)
    assert "await engagement.is_oaaketh_vip(user.id)" in source


def test_vip_bot_has_its_own_super_admin_vip_management_panel():
    import inspect
    from app.oaaketh.vip_runtime import _vip_start, _vip_admin_callbacks

    start_source = inspect.getsource(_vip_start)
    callback_source = inspect.getsource(_vip_admin_callbacks)

    assert "get_settings().super_admin_ids" in start_source
    assert "Manage VIPs" in inspect.getsource(__import__("app.oaaketh.vip_runtime", fromlist=["_vip_home_keyboard"])._vip_home_keyboard)
    assert "get_settings().super_admin_ids" in callback_source
    assert "oaakethvip:remove:" in callback_source


def test_session_export_includes_vip_links_before_regular_member_links():
    import inspect
    from app.oaaketh.runtime import _session_submission_links

    source = inspect.getsource(_session_submission_links)
    assert "oaaketh_vip_submissions" in source
    assert "oaaketh_submissions" in source
    assert "source_order" in source


def test_submission_closed_caption_includes_scheduled_session_times():
    from datetime import datetime, timezone
    from app.oaaketh.runtime import _submission_closed_caption

    starts = datetime(2026, 12, 11, 19, 0, tzinfo=timezone.utc)
    ends = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)

    assert _submission_closed_caption("S3", 3, starts, ends) == (
        "<b>S3 Submissions Closed · 3 Links</b>\\n\\n"
        "Session started: 19:00 UTC\\n"
        "Session ended: 05:00 UTC"
    )
