from app.twitter import extract_tweet_links, parse_tweet_url


def test_parse_x_url():
    p = parse_tweet_url("https://x.com/example/status/123456789")
    assert p
    assert p.username == "example"
    assert p.tweet_id == "123456789"


def test_parse_bare_x_url_without_scheme():
    p = parse_tweet_url("x.com/example/status/123456789")
    assert p
    assert p.username == "example"
    assert p.tweet_id == "123456789"


def test_parse_twitter_and_mobile_urls_without_scheme():
    assert parse_tweet_url("twitter.com/example/status/123456789")
    assert parse_tweet_url("mobile.x.com/example/status/123456789")
    p = parse_tweet_url("x.com/i/status/123456789")
    assert p and p.tweet_id == "123456789"
    assert p.url == "https://x.com/i/status/123456789"


def test_extract_links_can_preserve_duplicates_for_review():
    source = (
        "x.com/example/status/123456789 "
        "https://x.com/example/status/123456789"
    )
    assert len(extract_tweet_links(source)) == 1
    assert len(extract_tweet_links(source, include_duplicates=True)) == 2
    assert extract_tweet_links("x.com/i/status/123456789") == [
        "https://x.com/i/status/123456789"
    ]


def test_reject_invalid():
    assert parse_tweet_url("hello") is None
    assert extract_tweet_links("not a link") == []
