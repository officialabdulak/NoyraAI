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
    "that could change the conversation quickly",
    "the next move matters more here",
    "there is still plenty to watch here",
    "the next step could tell us much more here",
    "there is still plenty to learn from what follows",
    "the response to this should reveal a lot over time",
    "the next few steps should make the direction much clearer for everyone watching",
    "there is enough here to make the next development genuinely worth paying attention to",
    "how this develops from here could say much more than the announcement itself",
    "the reaction over the next few steps may be more revealing than the headline itself",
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


# Words in this set are normal grammatical/conversational glue and are not
# treated as distinctive vocabulary. Repeating them does not make replies look
# coordinated. Meaning-bearing nouns, verbs and adjectives are intentionally
# NOT included here.
LEXICAL_STOPWORDS = SOURCE_STOPWORDS | {
    "am", "being", "can", "cant", "could", "did", "do", "does", "doing",
    "dont", "had", "having", "may", "might", "must", "shall", "should",
    "would", "wont", "yet", "still", "already", "also", "even", "really",
    "quite", "pretty", "very", "much", "many", "some", "any", "all", "each",
    "every", "another", "other", "same", "own", "than", "then", "now", "next",
    "today", "soon", "well", "way", "ways", "thing", "things", "something",
    "someone", "people", "one", "two", "first", "last", "keep", "keeps",
    "make", "makes", "made", "making", "get", "gets", "got", "getting",
    "see", "seeing", "seen", "look", "looks", "looking", "seem", "seems",
    "feel", "feels", "feeling", "think", "thinks", "thinking", "say", "says",
    "saying", "go", "goes", "going", "come", "comes", "coming", "use", "uses",
    "using", "used", "give", "gives", "giving", "take", "takes", "taking",
    "good", "better", "best", "new", "big", "small", "real", "clear",
}


def _protected_source_terms(
    source_text: str | None,
) -> set[str]:
    """
    Preserve names/tickers that may genuinely need to appear in many replies.

    We only protect obvious entity-like tokens:
    - @handles
    - $TICKERS
    - ALL-CAPS symbols
    - CamelCase / mid-sentence capitalized names

    Ordinary source vocabulary is NOT protected, because creators should use
    synonyms instead of echoing the same nouns/verbs repeatedly.
    """
    text = source_text or ""
    protected: set[str] = set()

    for handle in re.findall(
        r"@[A-Za-z0-9_]+",
        text,
    ):
        protected.add(
            handle.lstrip("@").lower()
        )

    for ticker in re.findall(
        r"\$[A-Za-z][A-Za-z0-9]{1,11}",
        text,
    ):
        protected.add(
            ticker.lstrip("$").lower()
        )

    raw_tokens = re.findall(
        r"\b[A-Za-z][A-Za-z0-9_'-]*\b",
        text,
    )

    for index, token in enumerate(
        raw_tokens
    ):
        clean = token.strip(
            "'_-"
        )

        if not clean:
            continue

        # ALL-CAPS symbols / names.
        if (
            len(clean) >= 2
            and clean.upper() == clean
            and any(
                ch.isalpha()
                for ch in clean
            )
        ):
            protected.add(
                clean.lower()
            )
            continue

        # CamelCase or a capitalized entity away from the sentence opening.
        has_inner_upper = any(
            ch.isupper()
            for ch in clean[1:]
        )

        if (
            has_inner_upper
            or (
                index > 0
                and clean[0].isupper()
                and len(clean) >= 3
            )
        ):
            protected.add(
                clean.lower()
            )

    return protected


def _lexical_root(
    token: str,
) -> str:
    """
    Lightweight word-family normalization so simple forms count together:
    improve / improves / improved / improving -> roughly the same family.
    """
    value = (
        token
        or ""
    ).lower().strip("'")

    if len(value) <= 4:
        return value

    if value.endswith("ies") and len(value) > 5:
        value = value[:-3] + "y"
    elif value.endswith("ing") and len(value) > 6:
        value = value[:-3]
        if (
            len(value) >= 2
            and value[-1] == value[-2]
        ):
            value = value[:-1]
    elif value.endswith("ed") and len(value) > 5:
        value = value[:-2]
        if (
            len(value) >= 2
            and value[-1] == value[-2]
        ):
            value = value[:-1]
    elif value.endswith("es") and len(value) > 5:
        value = value[:-2]
    elif value.endswith("s") and len(value) > 5:
        value = value[:-1]

    # Make common e/no-e families converge: improve -> improv, improved -> improv.
    if (
        len(value) >= 6
        and value.endswith("e")
    ):
        value = value[:-1]

    return value


def content_words(
    text: str,
    *,
    source_text: str | None = None,
) -> list[str]:
    protected = _protected_source_terms(
        source_text
    )

    output: list[str] = []

    for token in words(
        text
    ):
        clean = token.strip("'")

        if not clean:
            continue

        if clean in LEXICAL_STOPWORDS:
            continue

        if clean in protected:
            continue

        # Tiny words are usually grammar/noise, not distinctive vocabulary.
        if len(clean) < 4:
            continue

        if clean.isdigit():
            continue

        output.append(
            clean
        )

    return output


def used_content_vocabulary(
    previous: list[str],
    *,
    source_text: str | None = None,
    limit: int = 260,
) -> list[str]:
    """
    Return visible words that have already appeared in earlier replies for
    this tweet. The list is suitable for putting directly into the model
    prompt as a "do not reuse" vocabulary bank.
    """
    seen_roots: set[str] = set()
    visible: list[str] = []

    for reply in previous:
        for token in content_words(
            reply,
            source_text=source_text,
        ):
            root = _lexical_root(
                token
            )

            if not root or root in seen_roots:
                continue

            seen_roots.add(
                root
            )
            visible.append(
                token
            )

            if len(visible) >= max(
                1,
                int(limit),
            ):
                return visible

    return visible


def lexical_reuse_reason(
    candidate: str,
    previous: list[str],
    *,
    source_text: str | None = None,
) -> str | None:
    """
    Hard cross-creator lexical diversity gate.

    A meaning-bearing word family may only be used once for a tweet. Normal
    grammar words and necessary names/tickers are exempt. This pushes later
    creators toward genuine synonyms instead of lightly rephrasing each other.
    """
    if not previous:
        return None

    used_roots: dict[str, str] = {}

    for old in previous:
        for token in content_words(
            old,
            source_text=source_text,
        ):
            root = _lexical_root(
                token
            )

            if root:
                used_roots.setdefault(
                    root,
                    token,
                )

    overlaps: list[str] = []

    for token in content_words(
        candidate,
        source_text=source_text,
    ):
        root = _lexical_root(
            token
        )

        if (
            root
            and root in used_roots
            and token not in overlaps
        ):
            overlaps.append(
                token
            )

    if not overlaps:
        return None

    return (
        "vocabulary_reused:"
        + ",".join(
            overlaps[:6]
        )
    )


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
    min_words: int = 4,
    max_words: int | None = None,
) -> QualityResult:
    settings = get_settings()

    # target_words remains advisory. min_words/max_words are the hard bounds
    # for this specific request. Existing callers that do not pass max_words
    # keep the configured global MAX_REPLY_WORDS behavior.
    clean_min_words = max(
        1,
        int(
            min_words
        ),
    )

    clean_max_words = max(
        clean_min_words,
        int(
            max_words
            if max_words is not None
            else settings.MAX_REPLY_WORDS
        ),
    )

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

    if "curious" in candidate_norm.split():
        return QualityResult(
            False,
            "banned_word:curious",
        )

    if word_count < clean_min_words:
        return QualityResult(
            False,
            (
                "too_short:"
                f"{word_count}"
                f"<{clean_min_words}"
            ),
        )

    if word_count > clean_max_words:
        return QualityResult(
            False,
            (
                "too_many_words:"
                f"{word_count}"
                f">{clean_max_words}"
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

    lexical_overlap = lexical_reuse_reason(
        raw_candidate,
        previous,
        source_text=source_text,
    )

    if lexical_overlap:
        return QualityResult(
            False,
            lexical_overlap,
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
