from app.resolver import parse_quest_code, _clean_role


def test_quest_code():
    assert parse_quest_code("41") == "#41"
    assert parse_quest_code("#41") == "#41"
    assert parse_quest_code("quest 41") is None



def test_open_beta_user_role_is_valid():
    assert _clean_role("user") == "user"
