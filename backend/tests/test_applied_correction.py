# ruff: noqa: F811
"""A correction is scoped, durable and cannot suppress later submission evidence."""

import json

import pytest
from test_application_queue import job, publish, workspace  # noqa: F401

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services.application_history import (
    Evidence,
    effective_history,
    export_tracker_update,
    import_evidence,
    mark_not_applied,
    submission_status,
)
from hiringcafe_autoapply.storage.application_repository import QueueError


def submitted(queue, repo, key="correction", **kwargs):
    publish(repo, job(key, score=85, availability="open", **kwargs))
    app = queue.add([key])[0]
    queue.repo.save(
        app.model_copy(
            update={
                "state": State.SUBMITTED,
                "history_status": "previously_submitted",
                "history_reference": "Synthetic candidate mistakenly marked applied",
            }
        )
    )
    queue.repo.db.commit()
    return queue.repo.get(app.id)


def test_imported_history_correction_survives_reimport_and_new_evidence_blocks(workspace):
    queue, repo, _ = workspace
    app = submitted(queue, repo)
    other = submitted(queue, repo, "different-job")
    item = Evidence(
        locator="row-1",
        employer="Synthetic Employer",
        role="Engineer",
        hiringcafe_id=app.hiringcafe_id,
        status="submitted",
    )
    import_evidence(queue.repo, "sheet:fixture", [item])
    assert "Marked as not applied" in mark_not_applied(queue, app.id, "I only saved this job")
    corrected = queue.repo.get(app.id)
    vacancy = queue.view(corrected)["vacancy"]
    assert corrected.state == State.NEEDS_INPUT
    assert corrected.history_status == "clear"
    assert corrected.approved_fingerprint is None
    assert (
        submission_status(queue.repo, corrected, effective_history(queue.repo, corrected, vacancy))
        == "none"
    )
    assert export_tracker_update(queue, corrected).status != "submitted"
    assert queue.repo.get(other.id) == other
    import_evidence(queue.repo, "sheet:fixture", [item])
    assert effective_history(queue.repo, corrected, vacancy)["outcome"] == "no_matching_record"
    count = queue.repo.db.execute("SELECT COUNT(*) FROM history_evidence").fetchone()[0]
    assert count == 1  # The source was retained, not deleted.
    import_evidence(queue.repo, "gmail:new", [item.model_copy(update={"locator": "new-receipt"})])
    history = effective_history(queue.repo, corrected, vacancy)
    assert submission_status(queue.repo, corrected, history) == "confirmed"
    assert "history_duplicate_review" in queue.view(corrected)["issues"]


def test_confirmed_attempt_is_retained_but_superseded_and_approval_revoked(workspace):
    queue, repo, _ = workspace
    app = submitted(queue, repo)
    db = queue.repo.db
    db.execute(
        "INSERT INTO submission_approvals VALUES (1,?,?,?,?,?,NULL)",
        (app.id, "a" * 64, "{}", "Synthetic approval", "2026-12-05T12:00:00+00:00"),
    )
    db.execute(
        "INSERT INTO submission_attempts VALUES (?,?,?,'confirmed_submitted',?,?,?)",
        (
            "attempt-old",
            app.id,
            1,
            "2026-12-05T12:00:00+00:00",
            "2026-12-05T12:00:00+00:00",
            json.dumps({"reference": "Mistaken confirmation"}),
        ),
    )
    db.commit()
    mark_not_applied(queue, app.id, "I mistakenly confirmed a submission")
    current = queue.repo.get(app.id)
    history = effective_history(queue.repo, current, queue.view(current)["vacancy"])
    assert submission_status(queue.repo, current, history) == "none"
    state = db.execute("SELECT state FROM submission_attempts").fetchone()[0]
    assert state == "corrected_not_submitted"
    assert db.execute("SELECT invalidated_at FROM submission_approvals").fetchone()[0]
    detail = json.loads(
        db.execute(
            "SELECT detail FROM application_events WHERE action=?",
            ("application_marked_not_applied",),
        ).fetchone()[0]
    )
    assert detail["attempt_ids"] == ["attempt-old"]
    assert detail["prior_attempts"][0]["state"] == "confirmed_submitted"
    assert detail["prior_record"]["state"] == "submitted"
    with pytest.raises(QueueError, match="no longer"):
        mark_not_applied(queue, app.id, "Repeated correction")


@pytest.mark.parametrize("state", [State.SUBMITTING, State.UNVERIFIED])
def test_cannot_clear_an_inflight_or_uncertain_attempt(workspace, state):
    queue, repo, _ = workspace
    app = submitted(queue, repo)
    queue.repo.save(app.model_copy(update={"state": state}))
    queue.repo.db.commit()
    with pytest.raises(QueueError, match="active or uncertain"):
        mark_not_applied(queue, app.id, "Did not apply")
    assert not queue.repo.db.execute(
        "SELECT 1 FROM application_events WHERE action=?", ("application_marked_not_applied",)
    ).fetchone()


def test_correction_rechecks_fence_and_requires_reason(workspace):
    queue, repo, _ = workspace
    app = submitted(queue, repo)
    with pytest.raises(QueueError, match="Explain"):
        mark_not_applied(queue, app.id, " ")

    def stale():
        raise QueueError("stale candidate view")

    with pytest.raises(QueueError, match="stale"):
        mark_not_applied(queue, app.id, "Did not apply", validate=stale)
    assert queue.repo.get(app.id) == app


@pytest.mark.parametrize("state", [State.CLOSED, State.WITHDRAWN])
def test_correction_does_not_reopen_a_closed_or_withdrawn_record(workspace, state):
    queue, repo, _ = workspace
    app = submitted(queue, repo)
    queue.repo.save(app.model_copy(update={"state": state}))
    queue.repo.db.commit()
    mark_not_applied(queue, app.id, "I did not submit this application")
    assert queue.repo.get(app.id).state == state
