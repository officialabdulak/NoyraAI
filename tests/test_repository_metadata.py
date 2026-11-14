import json

from app.repository import _decode_json_object


def test_decode_json_object_accepts_asyncpg_jsonb_string():
    value = json.dumps({"daily_credits_used": 12, "purchased_credits_used": 3})

    assert _decode_json_object(value) == {
        "daily_credits_used": 12,
        "purchased_credits_used": 3,
    }


def test_decode_json_object_preserves_decoded_mapping():
    value = {"daily_credits_used": 5}

    assert _decode_json_object(value) is value


def test_decode_json_object_safely_handles_invalid_or_non_object_values():
    assert _decode_json_object("not-json") == {}
    assert _decode_json_object('["not", "an", "object"]') == {}
    assert _decode_json_object(None) == {}
