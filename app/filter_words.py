from __future__ import annotations

import re


def parse_filter_words(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize a user's comma/newline-separated blocked terms."""
    if isinstance(raw, (list, tuple)):
        values = raw
    else:
        values = re.split(r"[,;\\n]+", str(raw or ""))
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        phrase = re.sub(r"\\s+", " ", str(value or "")).strip()
        key = phrase.casefold()
        if not phrase or key in seen:
            continue
        if len(phrase) > 80:
            raise ValueError("Each filter word or phrase must be 80 characters or fewer.")
        if len(result) >= 40:
            raise ValueError("You can save up to 40 filter words or phrases.")
        result.append(phrase)
        seen.add(key)
    return result


def find_filtered_phrase(text: str, filters: list[str] | tuple[str, ...] | None) -> str | None:
    """Return the first blocked phrase found, using case-insensitive whole-term matching."""
    candidate = str(text or "")
    for phrase in filters or []:
        term = str(phrase or "").strip()
        if term and re.search(r"(?<!\\w)" + re.escape(term) + r"(?!\\w)", candidate, re.IGNORECASE):
            return term
    return None
