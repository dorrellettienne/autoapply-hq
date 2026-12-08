"""Candidate corrections preserve approval and submission boundaries atomically."""

import sqlite3

import pytest
from test_local_hq import add, local, observation, values  # noqa: F401

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services import application_submission as submission
from hiringcafe_autoapply.services import local_hq as ui
from hiringcafe_autoapply.storage.application_repository import QueueError

pytest_plugins = ("test_application_queue",)
FIELD = "browser-" + "a" * 20


def approved_case(workspace):
    queue, jobs, settings = workspace
    app = add(queue, jobs, "answer-correction")
    queue.reconcile(app.id, "clear", "Synthetic candidate confirmation")
    observation(queue, app)
    answer = submission.ScreeningAnswer(question_id=FIELD, value="Old", source="Synthetic")
    submission.record_answer(queue.repo, app.id, answer)
    queue.repo.save(
        queue.repo.get(app.id).model_copy(
            update={
                "state": State.APPROVED,
                "materials_version": 1,
                "materials_fingerprint": "a" * 64,
                "approved_version": 1,
                "approved_fingerprint": "a" * 64,
            }
        )
    )
    queue.repo.db.execute(
        "INSERT INTO submission_approvals VALUES (NULL,?,?,?,?,?,NULL)",
        (app.id, "b" * 64, "{}", "Synthetic", submission.now()),
    )
    queue.repo.db.commit()
    return queue, settings, app.id, answer


def test_correction_revokes_exact_approval_and_keeps_cv(local):  # noqa: F811
    queue, _, app_id, answer = approved_case(local)
    result = submission.record_answer_correction(
        queue, app_id, answer.model_copy(update={"value": "Corrected"})
    )
    assert result["approval_invalidated"]
    assert submission.answers(queue.repo, app_id)[FIELD]["value"] == "Corrected"
    current = queue.repo.get(app_id)
    assert current.state == State.REVIEW
    assert current.materials_version == 1
    assert current.materials_fingerprint == "a" * 64
    assert current.approved_version is None
    assert submission.latest_approval(queue.repo, app_id) is None
    assert submission.attempts(queue.repo, app_id) == []


def test_stale_correction_and_storage_failure_are_atomic(local):  # noqa: F811
    queue, _, app_id, answer = approved_case(local)

    def stale(_):
        assert queue.repo.db.in_transaction
        raise QueueError("Application changed")

    with pytest.raises(QueueError, match="changed"):
        submission.record_answer_correction(
            queue, app_id, answer.model_copy(update={"value": "Wrong"}), validate=stale
        )
    queue.repo.db.execute(
        "CREATE TEMP TRIGGER fail_approval BEFORE UPDATE ON submission_approvals "
        "BEGIN SELECT RAISE(ABORT,'synthetic storage failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="storage failure"):
        submission.record_answer_correction(
            queue, app_id, answer.model_copy(update={"value": "Wrong"})
        )
    assert submission.answers(queue.repo, app_id)[FIELD]["value"] == "Old"
    assert queue.repo.get(app_id).state == State.APPROVED
    assert submission.latest_approval(queue.repo, app_id) is not None


@pytest.mark.parametrize("state", [State.SUBMITTING, State.UNVERIFIED, State.SUBMITTED])
def test_correction_blocks_existing_submission(local, state):  # noqa: F811
    queue, _, app_id, answer = approved_case(local)
    queue.repo.save(queue.repo.get(app_id).model_copy(update={"state": state}))
    queue.repo.db.commit()
    with pytest.raises(QueueError, match="existing attempt"):
        submission.record_answer_correction(
            queue, app_id, answer.model_copy(update={"value": "Wrong"})
        )
    assert submission.answers(queue.repo, app_id)[FIELD]["value"] == "Old"


def test_unchanged_answer_keeps_existing_approval(local):  # noqa: F811
    queue, _, app_id, answer = approved_case(local)
    before = submission.answers(queue.repo, app_id)[FIELD]
    result = submission.record_answer_correction(
        queue, app_id,
        answer.model_copy(update={"source": "Dashboard", "category": "notice_period"}),
    )
    assert submission.answers(queue.repo, app_id)[FIELD] == before
    assert not result["changed"]
    assert not result["approval_invalidated"]
    assert queue.repo.get(app_id).state == State.APPROVED


def test_dashboard_edits_saved_approved_answer_with_current_token(local, monkeypatch):  # noqa: F811
    queue, settings, app_id, _ = approved_case(local)
    monkeypatch.setattr(
        ui, "quality_status", lambda *_: {"outcome": "passed", "fingerprint": "a" * 64}
    )

    def review(current_queue, current_id):
        value = submission.answers(current_queue.repo, current_id)[FIELD]["value"]
        return (
            {
                "snapshot": {
                    "materials_version": 1,
                    "fields": [
                        {
                            "id": FIELD, "label": "Notice period", "type": "text",
                            "category": "other", "requirement": "required", "value": value,
                        }
                    ],
                },
                "blockers": [],
            },
            False,
        )

    monkeypatch.setattr(ui, "current_review", review)
    request = values(settings, app_id, "answer", field=FIELD, value="  Corrected  ")
    result = ui.action(settings, request)
    assert "Previous approval revoked" in result
    assert submission.answers(queue.repo, app_id)[FIELD]["value"] == "Corrected"
    assert queue.repo.get(app_id).state == State.REVIEW
    with pytest.raises(QueueError, match="changed"):
        ui.action(settings, request)


@pytest.mark.parametrize("guard", ["worker", "policy"])
def test_dashboard_rechecks_guards_after_acquiring_write_lock(local, monkeypatch, guard):  # noqa: F811
    queue, settings, app_id, _ = approved_case(local)
    if guard == "policy":
        queue.repo.save(queue.repo.get(app_id).model_copy(update={
            "state": State.QUEUED, "materials_version": 0,
            "approved_version": None, "approved_fingerprint": None,
        }))
        queue.repo.db.commit()
    before = submission.answers(queue.repo, app_id)
    fields = [{
        "id": FIELD, "label": "Notice period", "type": "text", "category": "other",
        "requirement": "required", "value": "Old",
    }]
    monkeypatch.setattr(
        ui, "current_review", lambda *_: ({"snapshot": {"fields": fields}, "blockers": []}, False)
    )
    checked = []

    def worker(current_queue, *_):
        checked.append(current_queue.repo.db.in_transaction)
        if guard == "worker" and current_queue.repo.db.in_transaction:
            raise QueueError("Worker became active")

    def policy(current_queue, *_):
        allowed = set() if current_queue.repo.db.in_transaction else {app_id}
        return allowed, allowed, None

    monkeypatch.setattr(ui, "require_worker_action", worker)
    monkeypatch.setattr(ui, "policy_context", policy)
    request = values(settings, app_id, "answer", field=FIELD, value="Corrected")
    with pytest.raises(QueueError, match="Worker became active|CV materials are not registered"):
        ui.action(settings, request)
    assert checked == [False, True]
    assert submission.answers(queue.repo, app_id) == before
    assert submission.latest_approval(queue.repo, app_id) is not None
