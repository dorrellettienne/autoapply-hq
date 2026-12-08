"""Progress must explain stopped work without claiming preparation or approval."""

import pytest
from test_application_queue import workspace  # noqa: F401
from test_local_hq import add, local, observation  # noqa: F401

from hiringcafe_autoapply.services import hq_read, local_hq
from hiringcafe_autoapply.services.application_browser import save_observation


def test_no_request_exposes_missing_permission_in_real_projection(local):  # noqa: F811
    queue, jobs, settings = local
    app = add(queue, jobs, "progress-no-permission")
    result = hq_read.projection(settings)["applications"][0]
    assert result["id"] == app.id
    assert result["progress"]["stage"] == 0
    assert "permission" in result["progress"]["label"]
    assert not result["review_ready"]
    assert not result["progress"]["registered"]
    assert queue.repo.db.execute("SELECT count(*) FROM orchestration_requests").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("outcome", "blockers", "label"),
    [
        ("not_assessed", [], "quality checks pending"),
        ("failed", ["evidence_review_missing"], "quality needs review: evidence review missing"),
        ("assessment_stale", ["quality_assessment_no_longer_current"], "quality needs review"),
        ("passed", [], "CV ready for review"),
    ],
)
def test_registered_quality_labels(local, monkeypatch, outcome, blockers, label):  # noqa: F811
    queue, jobs, settings = local
    app = add(queue, jobs, "progress-quality")
    app.materials_version = 1
    monkeypatch.setattr(
        local_hq, "quality_status", lambda *_: {"outcome": outcome, "blockers": blockers}
    )
    result = local_hq.cv_progress(queue, settings, app)
    assert label in result["label"]
    assert result["registered"]
    assert result["ready"] == (outcome == "passed")


def test_completed_without_materials_exposes_reconciliation(local, monkeypatch):  # noqa: F811
    queue, jobs, settings = local
    app = add(queue, jobs, "progress-missing-materials")
    monkeypatch.setattr(local_hq, "preparation_states", lambda *_a, **_k: {app.id: "completed"})
    result = local_hq.cv_progress(queue, settings, app)
    assert "reconciliation" in result["label"]
    assert not result["ready"] and not result["registered"]


@pytest.mark.parametrize("sign_in", [True, False])
def test_open_vacancy_with_inaccessible_form_exposes_next_step(local, sign_in):  # noqa: F811
    queue, jobs, settings = local
    app = add(queue, jobs, "progress-employer-login")
    queue.reconcile(app.id, "clear", "Synthetic candidate history")
    observation(queue, app)
    old = local_hq.latest_observation(queue.repo, app.id)
    raw = {
        k: v for k, v in old.items() if k not in {"fingerprint", "first_observed_at", "observed_at"}
    }
    raw.update(
        form_accessible=False,
        authentication="required" if sign_in else "unknown",
        browser_blockers=[
            "manual_authentication_required" if sign_in else "application_form_unverified"
        ],
    )
    save_observation(queue.repo, app.id, raw)
    with queue.repo.db:
        queue.repo.event(app.id, "private_preparation_interest", {})
    result = hq_read.projection(settings)["applications"][0]
    assert "application_fields_unverified" in result["blockers"]
    assert "cv_not_prepared" in result["blockers"]
    assert "materials_quality_not_current" not in result["blockers"]
    assert result["verification_progress"]["phase"] == ("sign_in" if sign_in else "verification")
    assert ("sign-in" if sign_in else "Open the employer job page") in result[
        "verification_progress"
    ]["message"]
    assert not result["review_ready"]
    assert result["approval"] == "none" and result["submission"] == "none"


@pytest.mark.parametrize(
    ("blocker", "phase", "message"),
    [
        ("vacancy_identity_unverified", "identity_mismatch", "does not match this vacancy"),
        ("browser_navigation_failed", "navigation_retry", "could not be reached"),
    ],
)
def test_inconclusive_employer_check_explains_retry(local, blocker, phase, message):  # noqa: F811
    from hiringcafe_autoapply.services.destination_recovery import verification_progress

    queue, jobs, settings = local
    app = add(queue, jobs, "progress-employer-blocker")
    queue.reconcile(app.id, "clear", "Synthetic candidate history")
    observation(queue, app)
    old = local_hq.latest_observation(queue.repo, app.id)
    raw = {
        k: v for k, v in old.items()
        if k not in {"fingerprint", "first_observed_at", "observed_at"}
    }
    raw.update(
        availability="unknown",
        form_accessible=False,
        authentication="unknown",
        browser_blockers=[blocker],
    )
    save_observation(queue.repo, app.id, raw)

    result = verification_progress(queue, settings, app.id, set())
    assert result["phase"] == phase
    assert message in result["message"]
    assert result["next_attempt_at"]


def test_durable_context_failure_explains_revalidation(local):  # noqa: F811
    from hiringcafe_autoapply.services.bridge import reserve_dispatch
    from hiringcafe_autoapply.services.cv_handoff import path
    from hiringcafe_autoapply.services.orchestration import issue_request, safe_write

    queue, jobs, settings = local
    app = add(queue, jobs, "progress-context-changed")
    _, request = issue_request(queue.repo, settings.orchestration_directory, app, "preparation", {})
    dispatch = reserve_dispatch(queue.repo, request, "worker", 1, hourly=True)
    safe_write(
        path(settings, dispatch["id"], "receipts"),
        {
            "request_id": request.request_id,
            "dispatch_id": dispatch["id"],
            "status": "review_required",
            "reason": "cv_context_changed",
        },
    )
    result = local_hq.cv_progress(queue, settings, app)
    assert "revalidate preparation before retrying" in result["label"]
    assert not result["ready"] and not result["registered"]
