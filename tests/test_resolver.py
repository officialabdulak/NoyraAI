from app.resolver import _clean_role
from app.twitter import parse_tweet_url


def test_numeric_input_is_not_an_x_tweet_link():
    assert parse_tweet_url("41") is None
    assert parse_tweet_url("#41") is None


def test_open_beta_user_role_is_valid():
    assert _clean_role("user") == "user"
