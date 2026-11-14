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



def test_source_phrase_copying_is_rejected_even_when_topic_words_are_relevant():
    result = deterministic_check(
        "The market still needs reliable liquidity",
        ["Better liquidity makes the market easier to use"],
        source_text="The market needs reliable liquidity for new users.",
        min_words=4,
        max_words=10,
    )
    assert not result.ok
    assert result.reason == "source_copy:3gram:needs_reliable_liquidity"


def test_source_two_word_overlap_is_not_rejected():
    result = deterministic_check(
        "That changes the outcome over time",
        [],
        source_text="Small decisions can compound over time.",
        min_words=4,
        max_words=10,
    )
    assert result.ok



def test_custom_mode_respects_creator_wording_without_default_style_filters():
    result = deterministic_check(
        "I'm curious how they handle this rollout!",
        [],
        source_text="The team is rolling out the new dashboard.",
        min_words=1,
        max_words=60,
        custom_mode=True,
    )
    assert result.ok


def test_custom_prompt_is_primary_and_separate_from_noyra_default_prompt():
    from app.prompts.generate_reply import build_custom_generation_prompt, build_generation_prompt

    custom_system, custom_user = build_custom_generation_prompt(
        tweet_text="We shipped a new wallet recovery flow.",
        author_username="example",
        custom_prompt="Write in my casual voice and use one short sentence.",
        previous_replies=[],
    )
    assert "Write in my casual voice" in custom_user
    assert "You are the writing engine inside Noyra" not in custom_system

    default_system, _ = build_generation_prompt(
        tweet_text="We shipped a new wallet recovery flow.",
        author_username="example",
        angle="direct_observation",
        creator_style={"custom_instructions": ""},
        client_policy={},
        previous_replies=[],
        recent_creator_replies=[],
        target_words=6,
        min_words=4,
        max_words=7,
        reply_style="balanced",
        is_client_tweet=False,
    )
    assert "You are the writing engine inside Noyra" in default_system



def test_basic_mode_uses_prompt_quality_without_house_style_hard_rejections():
    result = deterministic_check(
        "This is where it starts to matter",
        [],
        source_text="A new system is being introduced next week.",
        min_words=4,
        max_words=7,
        basic_mode=True,
    )
    assert result.ok
