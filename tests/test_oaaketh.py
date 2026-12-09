from app.oaaketh.engagement import (
    _reply_username,
    normalize_x_username,
    select_sample_tweets,
)


def test_random_sample_uses_five_when_at_least_five_submissions_exist():
    submissions = [{"tweet_id": str(index)} for index in range(150)]

    selected = select_sample_tweets(submissions)

    assert len(selected) == 5
    assert len({item["tweet_id"] for item in selected}) == 5
    assert all(item in submissions for item in selected)


def test_random_sample_uses_all_available_when_fewer_than_five():
    submissions = [{"tweet_id": str(index)} for index in range(3)]

    selected = select_sample_tweets(submissions)

    assert len(selected) == 3
    assert {item["tweet_id"] for item in selected} == {"0", "1", "2"}


def test_normalize_x_username_accepts_optional_at_sign():
    assert normalize_x_username("@Abdoul_01") == "abdoul_01"
    assert normalize_x_username("Abdoul_01") == "abdoul_01"


def test_normalize_x_username_rejects_invalid_values():
    import pytest

    with pytest.raises(ValueError):
        normalize_x_username("https://x.com/Abdoul")


def test_reply_username_reads_twitterapi_author_shape():
    assert _reply_username({"author": {"userName": "Abdoul"}}) == "abdoul"
