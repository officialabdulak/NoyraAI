from app.quality import normalize, normalized_hash, deterministic_check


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
