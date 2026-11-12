from __future__ import annotations

import hashlib


FORMALITY = [
    "casual",
    "casual",
    "balanced",
    "balanced",
    "professional",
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
    "direct",
    "compact conversational",
    "brief observation",
    "natural reaction",
    "short question when appropriate",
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
    "carefully stated",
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

    Length is intentionally NOT part of the stable creator profile.
    Every generated reply receives a separate random 4-10 word target,
    so one creator does not keep producing the same reply length.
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
