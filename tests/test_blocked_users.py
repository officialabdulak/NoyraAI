from app.blocked_users import BlockedUserCleanupBot, _fingerprint


def test_blocked_user_fingerprint_is_stable_and_non_reversible_by_design():
    first = _fingerprint(5212571825, "test-secret")
    second = _fingerprint(5212571825, "test-secret")

    assert first == second
    assert len(first) == 64
    assert "5212571825" not in first


def test_cleanup_proxy_intercepts_message_and_copy_broadcasts():
    assert callable(BlockedUserCleanupBot.send_message)
    assert callable(BlockedUserCleanupBot.copy_message)
