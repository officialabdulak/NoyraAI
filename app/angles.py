from __future__ import annotations

import hashlib
from collections import Counter


ANGLES = [
    "specific observation about one concrete detail",
    "practical implication for users",
    "short thoughtful reaction grounded in the post",
    "genuine question that follows naturally from the post",
    "product usability angle",
    "community or user experience angle",
    "technical implication without pretending expertise",
    "what changes compared with the previous situation",
    "one overlooked detail from the announcement",
    "concise agreement with a specific point and why",
    "implementation or execution angle",
    "adoption angle without hype",
    "clarity or simplicity angle",
    "real-world usefulness angle",
    "measured skepticism or curiosity where appropriate",
    "short conversational response focused on one detail",
    "developer or builder perspective where relevant",
    "new-user perspective where relevant",
    "long-term operational implication without speculation",
    "question about the next practical step",
    "tradeoff or limitation worth noticing",
    "why this detail may matter to existing users",
    "what would make this more useful in practice",
    "specific comparison implied by the post",
    "operational simplicity or friction angle",
    "user trust or reliability angle where relevant",
    "one detail that could affect adoption",
    "builder execution quality angle without generic praise",
    "how this changes the user workflow",
    "measured follow-up question about implementation",
]


def _stable_index(
    tweet_id: str,
    telegram_id: int,
    attempt: int,
    size: int,
) -> int:
    seed = (
        f"{tweet_id}:{telegram_id}:{attempt}"
        .encode("utf-8")
    )

    digest = hashlib.sha256(
        seed
    ).hexdigest()

    return int(
        digest,
        16,
    ) % size


def choose_angle(
    tweet_id: str,
    telegram_id: int,
    used_angles: list[str],
    attempt: int = 0,
) -> str:
    """
    Pick a reply angle with two goals:

    1. stable variation by creator/tweet/attempt
    2. prefer angles that have been used least for this tweet

    This helps spread replies across different conversational
    purposes instead of merely generating different wording for
    the same underlying thought.
    """
    if not ANGLES:
        return "specific observation about one concrete detail"

    counts = Counter(
        angle
        for angle in used_angles
        if angle in ANGLES
    )

    minimum_usage = min(
        counts.get(
            angle,
            0,
        )
        for angle in ANGLES
    )

    least_used = [
        angle
        for angle in ANGLES
        if counts.get(
            angle,
            0,
        ) == minimum_usage
    ]

    if not least_used:
        least_used = ANGLES[:]

    start = _stable_index(
        tweet_id=tweet_id,
        telegram_id=telegram_id,
        attempt=attempt,
        size=len(least_used),
    )

    return least_used[start]
