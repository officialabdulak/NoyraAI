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


def test_provider_tweet_normalizer_supports_socialdata_and_twitterapis_envelopes():
    from app.twitter import _normalize_tweet_response

    socialdata = [{
        "id": 2133637466498515150,
        "id_str": "2133637466498515150",
        "full_text": "A test post",
        "conversation_id": "2133637466498515150",
        "user": {"id_str": "12345", "screen_name": "example"},
        "favorite_count": 7,
        "reply_count": 2,
        "views_count": 99,
    }]
    result = _normalize_tweet_response(socialdata, {"2133637466498515150"})
    tweet = result["2133637466498515150"]
    assert tweet["text"] == "A test post"
    assert tweet["username"] == "example"
    assert tweet["author_id"] == "12345"
    assert tweet["conversation_id"] == "2133637466498515150"
    assert tweet["likes"] == 7
    assert tweet["replies"] == 2
    assert tweet["views"] == 99

    twitterapis = {
        "id": "2133637466498515150",
        "tweet": {
            "id": "2133637466498515150",
            "text": "A test post",
            "author": {"id": "12345", "username": "example"},
            "reply_count": 2,
        },
    }
    result = _normalize_tweet_response(twitterapis, {"2133637466498515150"})
    assert result["2133637466498515150"]["username"] == "example"
    assert result["2133637466498515150"]["author_id"] == "12345"


def test_provider_settings_are_registered_for_encrypted_storage():
    from app.config import Settings

    assert "SOCIALDATA_API_KEY" in Settings.model_fields
    assert "TWITTERAPIS_API_KEY" in Settings.model_fields
    assert "TWITTERAPI_IO_API_KEY" not in Settings.model_fields
