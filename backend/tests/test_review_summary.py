from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services import review_summary as r


@pytest.fixture
def app():
    return SimpleNamespace(id=1, state=State.REVIEW, materials_version=1)


def fixture_result(blockers=(), current=False, fields=()):
    return {
        "blockers": list(blockers),
        "approval_current": current,
        "fingerprint": "a" * 64,
        "snapshot": {"fields": list(fields)},
    }


def test_actual_automatic_approval_ready(app, monkeypatch):
    def check(*args, **kwargs):
        assert not kwargs.get("manual")
        return fixture_result()

    monkeypatch.setattr(r, "preflight", check)
    result = r.review_summary(None, app, {"outcome": "passed"}, {"issues": []})
    assert result["approval_ready"] and result["review_mode"] == "automatic"
    assert result["review_fingerprint"] == "a" * 64
    assert r.decision_label(app, result, {})["group"] == "ready"


def test_manual_fallback_never_shown_as_automatic(app, monkeypatch):
    monkeypatch.setattr(
        r,
        "preflight",
        lambda *args, manual=False: (
            fixture_result() if manual else fixture_result(["submission_platform_inspection_only"])
        ),
    )
    result = r.review_summary(None, app, {"outcome": "passed_with_warnings"}, {"issues": []})
    assert result["approval_ready"] and result["review_mode"] == "manual"


@pytest.mark.parametrize("state", [State.MATERIALS_READY, State.NEEDS_INPUT, State.PREPARING])
def test_passing_preflight_not_enough_without_review_state(app, state, monkeypatch):
    app.state = state
    monkeypatch.setattr(r, "preflight", lambda *a, **k: fixture_result())
    result = r.review_summary(None, app, {"outcome": "passed"}, {"issues": []})
    assert not result["approval_ready"] and not result["review_fingerprint"]
    assert "application_not_in_review_state" in result["review_blockers"]


@pytest.mark.parametrize(
    "state", [State.SUBMITTED, State.SUBMITTING, State.UNVERIFIED, State.CLOSED]
)
def test_terminal_or_attempt_states_preserved(app, state):
    app.state = state
    summary = r.review_summary(None, app, {"outcome": "passed"}, {"issues": []})
    base = {"group": "history", "status": "Preserved"}
    assert r.decision_label(app, summary, base) == base
    assert not summary["approval_ready"]


def test_existing_approval_is_not_new_review(app, monkeypatch):
    app.state = State.APPROVED
    monkeypatch.setattr(r, "preflight", lambda *a, **k: fixture_result(current=True))
    result = r.review_summary(None, app, {"outcome": "passed"}, {"issues": []})
    assert result["approval_current"] and not result["approval_ready"]
    assert r.decision_label(app, result, {})["status"] == "Current approval recorded"


def test_quality_or_candidate_blockers_do_not_expose_approval_fingerprint(app, monkeypatch):
    result = r.review_summary(None, app, {"outcome": "not_assessed"}, {"issues": []})
    assert result["review_blockers"] == ["materials_quality_not_current"]
    monkeypatch.setattr(
        r,
        "preflight",
        lambda *a, **k: fixture_result(
            ["required_field_unresolved:q"],
            fields=[
                {
                    "label": "Notice period",
                    "candidate_input": True,
                    "requirement": "required",
                    "value": None,
                }
            ],
        ),
    )
    result = r.review_summary(None, app, {"outcome": "passed"}, {"issues": []})
    assert result["questions"] == ["Notice period"]
    assert not result["approval_ready"] and result["review_fingerprint"] is None
