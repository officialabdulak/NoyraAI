from __future__ import annotations

import hashlib


FORMALITY = [
    "casual",
    "casual",
    "balanced",
    "balanced",
    "professional",
]

LENGTH = [
    "very short",
    "very short",
    "short",
    "short",
]

CASING = [
    "normal",
    "normal",
    "normal",
    "mostly lowercase",
]

QUESTIONS = [
    "rare",
    "occasional",
    "occasional",
    "rare",
]

RHYTHM = [
    "one short sentence",
    "compact conversational",
    "direct and minimal",
    "brief observation",
    "short natural reaction",
]

OPENING_STYLE = [
    "direct reaction",
    "specific observation",
    "question-first when natural",
    "implication-first",
    "detail-first",
]

CERTAINTY = [
    "measured",
    "measured",
    "confident but not absolute",
    "curious",
]

PUNCTUATION = [
    "simple",
    "simple",
    "light",
    "minimal",
]


def _pick(
    options: list[str],
    value: int,
    shift: int,
) -> str:
    return options[
        (value >> shift) % len(options)
    ]


def creator_style(
    telegram_id: int,
) -> dict:
    """
    Stable broad stylistic variation per creator.

    Replies stay deliberately short. Variation comes from tone,
    rhythm, opening style, certainty, and casing rather than length.
    """
    digest = int(
        hashlib.sha256(
            str(telegram_id).encode(
                "utf-8"
            )
        ).hexdigest(),
        16,
    )

    return {
        "formality": _pick(
            FORMALITY,
            digest,
            0,
        ),
        "length": _pick(
            LENGTH,
            digest,
            8,
        ),
        "casing": _pick(
            CASING,
            digest,
            16,
        ),
        "question_frequency": _pick(
            QUESTIONS,
            digest,
            24,
        ),
        "rhythm": _pick(
            RHYTHM,
            digest,
            32,
        ),
        "opening_style": _pick(
            OPENING_STYLE,
            digest,
            40,
        ),
        "certainty": _pick(
            CERTAINTY,
            digest,
            48,
        ),
        "punctuation": _pick(
            PUNCTUATION,
            digest,
            56,
        ),
        "emoji_policy": "avoid",
        "hashtag_policy": "avoid",
    }
