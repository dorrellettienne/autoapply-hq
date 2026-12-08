"""Regression tests for decision-oriented HQ display metadata."""

import pytest

from hiringcafe_autoapply.services.hq_workflow import workflow_for


@pytest.mark.parametrize(
    ("app", "preparation", "version", "policy", "group", "action"),
    [
        ({"protected": True}, "awaiting_claim", 1, True, "history", "none"),
        ({"state": "submitted"}, None, 1, True, "history", "none"),
        ({"state": "submission_unverified"}, None, 1, True, "attention", "review_history"),
        (
            {"state": "queued", "issues": ["vacancy_unknown"]},
            "awaiting_claim",
            None,
            True,
            "attention",
            "inspect",
        ),
        ({"state": "queued"}, "awaiting_claim", None, True, "preparing", "none"),
        ({"state": "queued"}, "review_required", None, True, "attention", "inspect"),
        ({"state": "queued"}, "completed", None, True, "attention", "inspect"),
        ({"state": "ready_for_review"}, None, 1, True, "attention", "quality"),
        ({"state": "queued"}, None, None, False, "new", "review_policy"),
        ({"state": "queued"}, None, None, True, "new", "inspect"),
        ({"state": "needs_input"}, None, 1, True, "attention", "inspect"),
        ({"state": "assessment_required"}, None, None, True, "new", "inspect"),
    ],
)
def test_workflow_does_not_bypass_backend(app, preparation, version, policy, group, action):
    result = workflow_for(app, preparation, version, policy)
    assert result["group"] == group
    assert result["next_action"] == action
    assert result["status"]


def test_unpublished_request_respects_absolute_queued_deadline():
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from hiringcafe_autoapply.models.application import fingerprint
    from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
    from hiringcafe_autoapply.services.hq_workflow import preparation_states
    from hiringcafe_autoapply.storage.application_repository import APPLICATION_SCHEMA

    stamp = datetime.now(UTC)
    body = {
        "version": 1,
        "kind": "preparation",
        "application_id": 1,
        "hiringcafe_id": "fixture",
        "payload": {},
    }
    key = fingerprint(body)
    item = OrchestrationRequest(**body, request_id=key, request_fingerprint=key, created_at=stamp)
    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        db.execute("INSERT INTO orchestration_requests VALUES (?,?)", (key, item.model_dump_json()))
        assert preparation_states(db, stamp + timedelta(hours=60), {1}) == {1: "queued"}
        assert preparation_states(db, stamp + timedelta(days=4), {1}) == {1: "expired"}
