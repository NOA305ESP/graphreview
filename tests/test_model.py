"""Model layer: parsing robustness, error separation, backend selection."""

import pytest

from graphreview.review.model import (
    ModelResponseError,
    extract_findings,
    get_backend,
)


def test_prose_with_brackets_before_json_still_parses():
    content = (
        "Looking at x = items[0] and the diagram [see fig. 1], my findings:\n"
        '[{"file": "a.py", "line": 3, "severity": "high",'
        ' "claim": "bug", "evidence": "f"}]'
    )
    out = extract_findings(content)
    assert len(out) == 1 and out[0]["evidence"] == "f"


def test_explicit_empty_array_is_a_valid_empty_result():
    assert extract_findings("[]") == []
    assert extract_findings("No issues found. []") == []


def test_unparseable_response_raises_instead_of_looking_clean():
    with pytest.raises(ModelResponseError):
        extract_findings("Everything looks fine to me, no JSON here.")
    with pytest.raises(ModelResponseError):
        extract_findings(None)
    with pytest.raises(ModelResponseError):
        extract_findings('[{"file": "a.py", ')  # truncated


def test_brackets_inside_strings_do_not_break_balance():
    content = '[{"claim": "array index a[0] is wrong", "file": "a.py", "line": 1, "evidence": "g", "severity": "low"}]'
    out = extract_findings(content)
    assert len(out) == 1


def test_no_silent_mock_default(monkeypatch):
    for var in ("GRAPHREVIEW_BASE_URL", "GRAPHREVIEW_MODEL_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir("/")  # no .env in cwd
    with pytest.raises(ValueError):
        get_backend(None)
    assert get_backend("mock").name == "mock"
