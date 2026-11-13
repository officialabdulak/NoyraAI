from app.quality import normalize, normalized_hash, deterministic_check, judge_pass


def test_normalization():
    assert normalize("Hello,   World!!") == "hello world"


def test_exact_duplicate_rejected():
    r = deterministic_check("This makes onboarding much simpler", ["This makes onboarding much simpler"])
    assert not r.ok


def test_unique_reply_passes():
    r = deterministic_check(
        "Removing that extra step should make onboarding easier",
        ["The dashboard layout looks cleaner now"],
    )
    assert r.ok


def test_generic_emergency_filler_is_rejected():
    r = deterministic_check(
        "There is still plenty to learn from what follows",
        [],
        source_text=(
            "ZeruAI reads existing wallet history so old swaps and LP activity "
            "can count without making another transaction."
        ),
        min_words=4,
        max_words=10,
    )
    assert not r.ok
    assert r.reason == "generic_phrase"




def test_ultra_judge_accepts_a_good_human_reply():
    result = judge_pass(
        {
            "pass": True,
            "naturalness": 8,
            "relevance": 8,
            "genericness": 2,
            "spam_risk": 1,
            "unsupported_claim_risk": 0,
            "reason": "Specific and natural",
        }
    )
    assert result.ok


def test_ultra_judge_rejects_clear_low_relevance():
    result = judge_pass(
        {
            "pass": True,
            "naturalness": 8,
            "relevance": 6,
            "genericness": 2,
            "spam_risk": 1,
            "unsupported_claim_risk": 0,
            "reason": "Low relevance",
        }
    )
    assert not result.ok
    assert result.reason == "judge:relevance"



def test_natural_topic_vocabulary_can_repeat_across_replies():
    result = deterministic_check(
        "The market still needs reliable liquidity",
        ["Better liquidity makes the market easier to use"],
        source_text="The market needs reliable liquidity for new users.",
        min_words=4,
        max_words=10,
    )
    assert result.ok


def test_source_two_word_overlap_is_not_rejected():
    result = deterministic_check(
        "That changes the outcome over time",
        [],
        source_text="Small decisions can compound over time.",
        min_words=4,
        max_words=10,
    )
    assert result.ok
