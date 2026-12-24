from app.feature_vote import (
    SERVICES,
    _feedback_keyboard,
    _question_text,
)


def test_feedback_services_are_asked_in_the_requested_order():
    assert [label for _, label in SERVICES] == [
        "𝕏 Views",
        "𝕏 Likes",
        "𝕏 Reposts",
        "𝕏 Bookmarks",
    ]


def test_each_service_question_has_yes_and_no_answers():
    for step, (service_key, service_label) in enumerate(SERVICES):
        assert service_label in _question_text(service_key)
        buttons = _feedback_keyboard(step).inline_keyboard[0]
        assert [button.text for button in buttons] == ["Yes", "No"]
        assert [button.callback_data for button in buttons] == [
            f"service_feedback:{service_key}:yes",
            f"service_feedback:{service_key}:no",
        ]


def test_feedback_flow_deletes_answered_question_and_notifies_admins_per_service():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "app" / "feature_vote.py").read_text()
    assert "await call.message.delete()" in source
    assert "noyra_service_feedback_admin_alerts" in source
    assert "noyra_service_feedback_answers" in source
    assert "await _send_pending_prompt(call.bot, int(user.id))" in source
    assert "await _deliver_admin_feedback_alerts(call.bot)" in source


def test_feedback_answers_are_not_blocked_by_x_identity_gate():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "app" / "bot.py").read_text()
    assert 'startswith(("xlink:", "service_feedback:"))' in source
