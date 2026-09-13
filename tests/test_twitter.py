from app.twitter import parse_tweet_url


def test_parse_x_url():
    p = parse_tweet_url("https://x.com/example/status/123456789")
    assert p
    assert p.username == "example"
    assert p.tweet_id == "123456789"


def test_reject_invalid():
    assert parse_tweet_url("hello") is None
