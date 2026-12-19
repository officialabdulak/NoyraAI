from app.telegram_formatting import normalize_telegram_newlines


def test_normalize_literal_newline_sequences():
    assert normalize_telegram_newlines(r"First\\n\\nSecond") == "First\n\nSecond"


def test_normalize_literal_windows_newlines():
    assert normalize_telegram_newlines(r"First\\r\\nSecond") == "First\nSecond"


def test_preserve_real_newlines():
    assert normalize_telegram_newlines("First\n\nSecond") == "First\n\nSecond"
