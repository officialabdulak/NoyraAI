from app.resolver import parse_quest_code


def test_quest_code():
    assert parse_quest_code("41") == "#41"
    assert parse_quest_code("#41") == "#41"
    assert parse_quest_code("quest 41") is None
