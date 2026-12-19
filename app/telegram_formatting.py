"""Shared normalization for Telegram message text."""


def normalize_telegram_newlines(text: object) -> str:
    """Convert accidentally double-escaped newline sequences into real line breaks."""
    value = str(text)
    return value.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
