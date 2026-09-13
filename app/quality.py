from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .config import get_settings


GENERIC_PHRASES = {
    "this is huge",
    "game changer",
    "bullish",
    "massive move",
    "huge milestone",
    "love to see it",
    "the future is here",
    "this changes everything",
    "amazing project",
    "great project",
    "big things coming",
    "big move",
    "great stuff",
    "this is massive",
    "very bullish",
    "huge for the space",
}

MODELISH_OPENERS = (
    "what stands out",
    "the real value",
    "the key here",
    "interesting to see",
    "this is a strong",
    "great to see",
    "love how",
    "what makes this",
    "the biggest takeaway",
    "one thing that stands out",
    "this really shows",
    "this is exactly",
)

MODELISH_PATTERNS = (
    r"\bnot just\b.{0,80}\bbut\b",
    r"\bmore than just\b",
    r"\bthis is where\b",
    r"\bthe real question is\b",
    r"\bthe bigger picture\b",
    r"\bworth watching\b",
    r"\bexciting times ahead\b",
    r"\blooking forward to seeing\b",
)

LOW_VALUE_REACTIONS = {
    "nice",
    "nice one",
    "great",
    "awesome",
    "amazing",
    "interesting",
    "cool",
    "well done",
    "good one",
    "good project",
    "great project",
}


@dataclass
class QualityResult:
    ok: bool
    reason: str | None = None


def normalize(text: str) -> str:
    value = (text or "").strip().lower()
    value = re.sub(r"https?://\S+", "", value)
    value = re.sub(r"@[A-Za-z0-9_]+", "", value)
    value = re.sub(r"[^a-z0-9\s']", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def normalized_hash(text: str) -> str:
    return hashlib.sha256(
        normalize(text).encode("utf-8")
    ).hexdigest()


def words(text: str) -> list[str]:
    return normalize(text).split()


SOURCE_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "but", "by",
    "for", "from", "has", "have", "he", "her", "here", "his", "how",
    "i", "if", "in", "is", "it", "its", "just", "me", "more", "my",
    "no", "not", "of", "on", "or", "our", "so", "that", "the", "their",
    "them", "there", "they", "this", "to", "too", "up", "us", "was",
    "we", "were", "what", "when", "where", "which", "who", "why", "will",
    "with", "you", "your",
}


def source_overlap_reason(
    candidate: str,
    source_text: str,
) -> str | None:
    """
    Detect copied wording from the source tweet.

    We intentionally allow normal topic words to overlap. What is blocked is
    phrase-level copying:
    - any exact 3-word sequence from the tweet
    - a distinctive exact 2-word sequence where both words carry meaning
    - the whole candidate appearing inside the source text
    """
    candidate_tokens = words(
        candidate
    )
    source_tokens = words(
        source_text
    )

    if (
        len(candidate_tokens) < 2
        or len(source_tokens) < 2
    ):
        return None

    candidate_norm = " ".join(
        candidate_tokens
    )
    source_norm = " ".join(
        source_tokens
    )

    if (
        len(candidate_tokens) >= 3
        and candidate_norm in source_norm
    ):
        return "source_copy:full_phrase"

    source_trigrams = {
        tuple(
            source_tokens[i:i + 3]
        )
        for i in range(
            max(
                0,
                len(source_tokens) - 2,
            )
        )
    }

    for i in range(
        max(
            0,
            len(candidate_tokens) - 2,
        )
    ):
        gram = tuple(
            candidate_tokens[i:i + 3]
        )

        if gram in source_trigrams:
            return (
                "source_copy:3gram:"
                + "_".join(gram)
            )

    source_bigrams = {
        tuple(
            source_tokens[i:i + 2]
        )
        for i in range(
            max(
                0,
                len(source_tokens) - 1,
            )
        )
    }

    for i in range(
        max(
            0,
            len(candidate_tokens) - 1,
        )
    ):
        left, right = (
            candidate_tokens[i],
            candidate_tokens[i + 1],
        )

        distinctive = (
            left not in SOURCE_STOPWORDS
            and right not in SOURCE_STOPWORDS
            and len(left) >= 4
            and len(right) >= 4
        )

        if (
            distinctive
            and (left, right) in source_bigrams
        ):
            return (
                "source_copy:2gram:"
                f"{left}_{right}"
            )

    return None


def ngrams(
    text: str,
    n: int = 3,
) -> set[tuple[str, ...]]:
    tokens = words(text)

    if len(tokens) < n:
        return set()

    return {
        tuple(tokens[i:i + n])
        for i in range(
            len(tokens) - n + 1
        )
    }


def jaccard(
    a: set,
    b: set,
) -> float:
    if not a or not b:
        return 0.0

    return len(a & b) / len(a | b)


def _safe_float(
    value,
    default: float,
) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(
    value,
    default: int,
) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _judge_score(
    value,
    default: float,
) -> float:
    score = _safe_float(
        value,
        default,
    )

    if 0.0 <= score <= 10.0:
        return score * 10.0

    return score


def _starts_with_modelish_opening(
    normalized_text: str,
) -> bool:
    return any(
        normalized_text.startswith(opening)
        for opening in MODELISH_OPENERS
    )


def _contains_modelish_pattern(
    text: str,
) -> bool:
    normalized_text = normalize(text)

    return any(
        re.search(
            pattern,
            normalized_text,
            flags=re.IGNORECASE,
        )
        for pattern in MODELISH_PATTERNS
    )


def _has_excessive_punctuation(
    text: str,
) -> bool:
    if text.count("!") >= 3:
        return True

    if text.count("?") >= 3:
        return True

    if re.search(r"[!?]{3,}", text):
        return True

    return False


def _opening_signature(
    text: str,
    count: int,
) -> str:
    tokens = words(text)

    if not tokens:
        return ""

    return " ".join(
        tokens[:max(1, count)]
    )


def deterministic_check(
    candidate: str,
    previous: list[str],
    *,
    target_words: int | None = None,
    source_text: str | None = None,
) -> QualityResult:
    settings = get_settings()

    # target_words is intentionally advisory only. The generator uses it
    # to vary reply lengths, while this quality gate accepts any natural
    # reply from 4 words up to MAX_REPLY_WORDS. This avoids batch failures
    # when the model misses an exact requested count by one or two words.

    raw_candidate = (
        candidate
        or ""
    ).strip()

    candidate_norm = normalize(
        raw_candidate
    )

    candidate_words = words(
        raw_candidate
    )

    word_count = len(
        candidate_words
    )

    if not candidate_norm:
        return QualityResult(
            False,
            "empty_reply",
        )

    if word_count < 4:
        return QualityResult(
            False,
            f"too_short:{word_count}<4",
        )

    if word_count > settings.MAX_REPLY_WORDS:
        return QualityResult(
            False,
            (
                "too_many_words:"
                f"{word_count}"
                f">{settings.MAX_REPLY_WORDS}"
            ),
        )

    if len(raw_candidate) > 280:
        return QualityResult(
            False,
            "over_280_chars",
        )

    if source_text:
        overlap = source_overlap_reason(
            raw_candidate,
            source_text,
        )

        if overlap:
            return QualityResult(
                False,
                overlap,
            )

    if candidate_norm in GENERIC_PHRASES:
        return QualityResult(
            False,
            "generic_phrase",
        )

    if candidate_norm in LOW_VALUE_REACTIONS:
        return QualityResult(
            False,
            "low_value_reaction",
        )

    if _starts_with_modelish_opening(
        candidate_norm
    ):
        return QualityResult(
            False,
            "modelish_opening",
        )

    if _contains_modelish_pattern(
        raw_candidate
    ):
        return QualityResult(
            False,
            "modelish_pattern",
        )

    if _has_excessive_punctuation(
        raw_candidate
    ):
        return QualityResult(
            False,
            "excessive_punctuation",
        )

    candidate_hash = normalized_hash(
        raw_candidate
    )

    opening_word_count = max(
        1,
        int(settings.OPENING_WORD_COUNT),
    )

    opening = _opening_signature(
        raw_candidate,
        opening_word_count,
    )

    opening_count = 0

    candidate_ngrams = ngrams(
        raw_candidate
    )

    max_sequence_similarity = _safe_float(
        settings.MAX_SEQUENCE_SIMILARITY,
        0.82,
    )

    max_ngram_jaccard = _safe_float(
        settings.MAX_NGRAM_JACCARD,
        0.55,
    )

    max_opening_reuse = max(
        1,
        _safe_int(
            settings.MAX_OPENING_REUSE,
            1,
        ),
    )

    for old in previous:
        old_text = (
            old
            or ""
        ).strip()

        if not old_text:
            continue

        old_norm = normalize(
            old_text
        )

        if normalized_hash(
            old_text
        ) == candidate_hash:
            return QualityResult(
                False,
                "exact_duplicate",
            )

        sequence_similarity = (
            SequenceMatcher(
                None,
                candidate_norm,
                old_norm,
            ).ratio()
        )

        if (
            sequence_similarity
            >= max_sequence_similarity
        ):
            return QualityResult(
                False,
                (
                    "sequence_similarity:"
                    f"{sequence_similarity:.2f}"
                ),
            )

        ngram_similarity = jaccard(
            candidate_ngrams,
            ngrams(old_text),
        )

        if (
            ngram_similarity
            >= max_ngram_jaccard
        ):
            return QualityResult(
                False,
                (
                    "ngram_similarity:"
                    f"{ngram_similarity:.2f}"
                ),
            )

        old_opening = _opening_signature(
            old_text,
            opening_word_count,
        )

        if (
            opening
            and old_opening
            and old_opening == opening
        ):
            opening_count += 1

    if opening_count >= max_opening_reuse:
        return QualityResult(
            False,
            "opening_reused",
        )

    return QualityResult(
        True
    )


def parse_judge_json(
    text: str,
) -> dict:
    raw = (
        text
        or ""
    ).strip()

    raw = re.sub(
        r"^```(?:json)?\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    )

    raw = re.sub(
        r"\s*```$",
        "",
        raw,
    )

    try:
        parsed = json.loads(
            raw
        )

    except json.JSONDecodeError:
        match = re.search(
            r"\{.*\}",
            raw,
            flags=re.DOTALL,
        )

        if not match:
            raise

        parsed = json.loads(
            match.group(0)
        )

    if not isinstance(
        parsed,
        dict,
    ):
        raise ValueError(
            "Judge response must be a JSON object"
        )

    return parsed


def judge_pass(
    judge: dict,
) -> QualityResult:
    if not isinstance(
        judge,
        dict,
    ):
        return QualityResult(
            False,
            "judge:invalid_payload",
        )

    if not bool(
        judge.get("pass")
    ):
        reason = str(
            judge.get(
                "reason",
                "failed",
            )
        ).strip()

        return QualityResult(
            False,
            f"judge:{reason or 'failed'}",
        )

    naturalness = _judge_score(
        judge.get("naturalness"),
        0,
    )

    relevance = _judge_score(
        judge.get("relevance"),
        0,
    )

    genericness = _judge_score(
        judge.get("genericness"),
        100,
    )

    spam_risk = _judge_score(
        judge.get("spam_risk"),
        100,
    )

    unsupported_claim_risk = _judge_score(
        judge.get(
            "unsupported_claim_risk"
        ),
        100,
    )

    if naturalness < 72:
        return QualityResult(
            False,
            "judge:naturalness",
        )

    if relevance < 75:
        return QualityResult(
            False,
            "judge:relevance",
        )

    if genericness > 34:
        return QualityResult(
            False,
            "judge:generic",
        )

    if spam_risk > 30:
        return QualityResult(
            False,
            "judge:spam",
        )

    if unsupported_claim_risk > 20:
        return QualityResult(
            False,
            "judge:unsupported_claim",
        )

    return QualityResult(
        True
    )
