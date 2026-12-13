from app.x_identity import _profile_author_id, normalize_username


def test_normalize_x_username_accepts_handle_and_profile_url():
    assert normalize_username("@Abdul_Dev") == "Abdul_Dev"
    assert normalize_username("https://x.com/Abdul_Dev") == "Abdul_Dev"


def test_normalize_x_username_rejects_invalid_values():
    for value in ("", "@", "two words", "this_username_is_too_long"):
        try:
            normalize_username(value)
        except ValueError:
            continue
        raise AssertionError(f"Expected invalid username to be rejected: {value!r}")


def test_reply_author_id_uses_stable_x_user_id():
    assert _profile_author_id({"author": {"id": "12345", "userName": "example"}}) == "12345"
    assert _profile_author_id({"userId": "67890"}) == "67890"
