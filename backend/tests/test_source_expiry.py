# ruff: noqa: F811
"""Explicit source expiry retires only idle unsubmitted work through the sole runner."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_application_queue import job, publish, workspace  # noqa: F401
from test_local_hq import local  # noqa: F401

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services import destination_recovery as r
from hiringcafe_autoapply.storage.application_repository import QueueError


def setup(local):
    queue, jobs, settings = local
    vacancy = publish(
        jobs,
        job(
            "expired-fixture",
            description="Build software and test it.",
            availability="unknown",
            hiringcafe_url="https://hiringcafe.com/job/test-expired-fixture",
        ),
        at=queue.now,
    )
    app = queue.add([vacancy.hiringcafe_id])[0]
    evidence = {
        "hiringcafe_id": vacancy.hiringcafe_id,
        "source_url": str(vacancy.hiringcafe_url),
        "employer": vacancy.employer,
        "title": vacancy.title,
        "observed_at": datetime.now(UTC).isoformat(),
        "notice": "This job posting is no longer active and is not accepting applications.",
        "observer": "connected_browser",
    }
    return queue, settings, app, evidence


def test_source_expiry_is_staged_then_retired_once_without_submission_changes(
    local,  # noqa: F811
):
    queue, settings, app, evidence = setup(local)
    original_history = app.history_status
    r.stage_source_expiry(queue, settings, app.id, evidence)
    assert queue.repo.get(app.id).state == app.state
    first = r.consume_candidates(queue, settings, limit=2)
    assert first == (0, [{"application_id": app.id, "status": "source_expired_recorded"}])
    assert queue.repo.get(app.id).state == State.CLOSED
    assert queue.repo.get(app.id).history_status == original_history
    events = queue.repo.db.execute("SELECT count(*) FROM application_events").fetchone()[0]
    assert r.consume_candidates(queue, settings, limit=2) == (0, [])
    assert queue.repo.db.execute("SELECT count(*) FROM application_events").fetchone()[0] == events
    assert queue.repo.db.execute("SELECT count(*) FROM submission_attempts").fetchone() == (0,)


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Other job"},
        {"employer": "Other employer"},
        {"source_url": "https://hiringcafe.com/job/wrong"},
        {"source_url": "https://other.example/job/test-expired-fixture"},
        {"notice": "No results found"},
        {"observed_at": (datetime.now(UTC) - timedelta(days=2)).isoformat()},
    ],
)
def test_source_expiry_requires_exact_fresh_explicit_evidence(
    local,
    change,  # noqa: F811
):
    queue, settings, app, evidence = setup(local)
    with pytest.raises(QueueError):
        r.stage_source_expiry(queue, settings, app.id, evidence | change)
    assert queue.repo.get(app.id).state == app.state


def test_independently_open_employer_status_wins_over_board_expiry(
    local,
    monkeypatch,  # noqa: F811
):
    queue, settings, app, evidence = setup(local)
    r.stage_source_expiry(queue, settings, app.id, evidence)
    view = queue.view(app) | {"employer_availability": {"availability": "open"}}
    monkeypatch.setattr(queue, "queue", lambda: [view])
    assert r.consume_candidates(queue, settings, limit=2) == (
        0,
        [{"application_id": app.id, "status": "source_expired_employer_status_retained"}],
    )
    assert queue.repo.get(app.id).state == app.state


def test_source_expiry_never_closes_approved_or_submitted_work(
    local,  # noqa: F811
):
    queue, _, app, evidence = setup(local)
    view = queue.view(app)
    record = {"identity": r.recovery_identity(view["vacancy"]), "source_expiry": evidence}
    for state in (State.APPROVED, State.SUBMITTING, State.SUBMITTED):
        view["application"] = SimpleNamespace(
            id=app.id, state=state, materials_version=1, history_status="clear"
        )
        assert r.consume_source_expiry(queue, record, view) == "source_expiry_requires_review"
    assert queue.repo.get(app.id).state == app.state
