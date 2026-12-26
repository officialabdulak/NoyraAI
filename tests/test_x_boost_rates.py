from decimal import Decimal

import pytest

from app import secure_config


def test_x_boost_rate_defaults_cover_current_credit_services():
    assert secure_config._X_BOOST_RATE_DEFAULTS["comments_random"] == "20"
    assert secure_config._X_BOOST_RATE_DEFAULTS["comments_custom"] == "25"
    assert secure_config._X_BOOST_RATE_DEFAULTS["views_slow_regular"] == "10"
    assert secure_config._X_BOOST_RATE_DEFAULTS["views_quick_regular"] == "15"


def test_x_boost_rate_key_rejects_unknown_or_injected_keys():
    with pytest.raises(ValueError):
        secure_config._x_boost_rate_key("followers")
    with pytest.raises(ValueError):
        secure_config._x_boost_rate_key("likes_regular;DROP TABLE users")


def test_x_boost_rate_validation_allows_fractional_likes_only():
    assert secure_config._normalize_x_boost_rate("likes_regular", "2.75") == "2.75"
    assert secure_config._normalize_x_boost_rate("comments_random", "20") == "20"
    with pytest.raises(ValueError):
        secure_config._normalize_x_boost_rate("comments_random", "20.5")
    with pytest.raises(ValueError):
        secure_config._normalize_x_boost_rate("likes_regular", "2.555")
    with pytest.raises(ValueError):
        secure_config._normalize_x_boost_rate("likes_regular", "-1")
    with pytest.raises(ValueError):
        secure_config._normalize_x_boost_rate("likes_regular", "100001")
