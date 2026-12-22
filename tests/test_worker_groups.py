import pytest

from app.workers import _worker_group


@pytest.mark.parametrize("group", ["xviews", "bookmarks", "b1", "b2", "b", "a", "all"])
def test_worker_group_accepts_supported_groups(monkeypatch, group):
    monkeypatch.setenv("NOYRA_WORKER_GROUP", group)

    assert _worker_group() == group


def test_worker_group_normalizes_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("NOYRA_WORKER_GROUP", "  BOOKMARKS  ")

    assert _worker_group() == "bookmarks"


def test_worker_group_rejects_unknown_group(monkeypatch):
    monkeypatch.setenv("NOYRA_WORKER_GROUP", "unknown")

    with pytest.raises(ValueError, match="NOYRA_WORKER_GROUP"):
        _worker_group()
