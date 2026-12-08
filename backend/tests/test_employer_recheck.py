import json
from datetime import UTC, datetime, timedelta

import pytest
from test_application_queue import workspace  # noqa: F401
from test_local_hq import add, local, observation, values  # noqa: F401

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services import destination_recovery as recovery
from hiringcafe_autoapply.services import local_hq as ui
from hiringcafe_autoapply.services import orchestration
from hiringcafe_autoapply.services.application_browser import Destination, latest_observation
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def recheck(local, monkeypatch):  # noqa: F811
    q, jobs, settings = local
    app = add(q, jobs, "recheck")
    observation(q, app)
    target = Destination(
        hiringcafe_id=app.hiringcafe_id, url="https://example.com/jobs/recheck",
        reference="https://example.com/jobs/recheck", source="employer_careers",
    )
    monkeypatch.setattr(recovery, "inspection_target", lambda *a, **kw: target)
    monkeypatch.setattr(
        recovery, "recovery_plan", lambda *a, **kw: {"offers": [{"application_id": app.id}]}
    )
    return q, settings, app


def test_recheck_queues_without_verifying_and_preserves_cooldown(recheck, monkeypatch):
    q, settings, app = recheck
    before = latest_observation(q.repo, app.id)
    future = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(orchestration, "inspection_retry_at", lambda _: future)
    message = ui.perform_action(settings, values(settings, app.id, "recheck_employer"))
    assert "cooldown is preserved" in message
    pending = recovery.candidate_status(settings.orchestration_directory, app.id)
    assert pending["status"] == "pending" and pending["recheck"]
    assert datetime.fromisoformat(pending["not_before"]) == future
    assert latest_observation(q.repo, app.id) == before
    assert "already queued" in recovery.stage_recheck(q, settings, app.id)
    assert recovery.candidate_status(settings.orchestration_directory, app.id) == pending
    monkeypatch.setattr(orchestration, "inspect_target", lambda *a: pytest.fail("cooldown bypass"))
    assert recovery.consume_candidates(q, settings, limit=2) == (0, [])


@pytest.mark.parametrize("accessible", [True, False])
def test_due_recheck_uses_real_inspection_result(recheck, monkeypatch, accessible):
    q, settings, app = recheck
    monkeypatch.setattr(
        orchestration, "inspection_retry_at", lambda _: datetime.now(UTC) - timedelta(seconds=1)
    )
    recovery.stage_recheck(q, settings, app.id)
    calls = []

    def inspect(queue, current, job, target):
        from hiringcafe_autoapply.services.application_browser import save_observation

        calls.append(current.id)
        data = latest_observation(queue.repo, current.id)
        data["form_accessible"] = accessible
        save_observation(queue.repo, current.id, data)
        return True

    monkeypatch.setattr(orchestration, "inspect_target", inspect)
    count, results = recovery.consume_candidates(q, settings, limit=1)
    assert count == 1 and calls == [app.id]
    expected = "verified_handoff_staged" if accessible else "employer_verification_inconclusive"
    assert results[0]["status"] == expected
    assert recovery.candidate_status(settings.orchestration_directory, app.id)["status"] == expected
    assert q.repo.get(app.id).approved_version is None


@pytest.mark.parametrize("state", [State.WITHDRAWN, State.SUBMITTED, State.APPROVED])
def test_recheck_rejects_inactive_or_approved_application(recheck, state):
    q, settings, app = recheck
    with q.repo.db:
        q.repo.save(q.repo.get(app.id).model_copy(update={"state": state}))
    with pytest.raises(QueueError):
        ui.perform_action(settings, values(settings, app.id, "recheck_employer"))
    assert not recovery.candidate_path(settings.orchestration_directory, app.id).exists()


def test_recheck_obeys_destination_rate_limit(recheck, monkeypatch):
    q, settings, app = recheck
    monkeypatch.setattr(
        orchestration, "inspection_retry_at", lambda _: datetime.now(UTC) - timedelta(seconds=1)
    )
    until = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    path = settings.orchestration_directory / "destination-attempts" / f"{app.id}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"rate_limited_until": until}))
    assert "cooldown" in recovery.stage_recheck(q, settings, app.id)
    record = recovery.candidate_status(settings.orchestration_directory, app.id)
    assert record["not_before"] == until


def test_route_can_be_queued_during_rate_limit_without_permitting_inspection(recheck):
    q, settings, app = recheck
    directory = settings.orchestration_directory
    target = recovery.inspection_target(q, directory, app, q.view(app)["vacancy"])
    orchestration.safe_write(
        directory / "destinations" / f"{app.id}.json", target.model_dump(mode="json")
    )
    orchestration.safe_write(directory / "destination-attempts" / f"{app.id}.json", {
        "rate_limited_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "rate_limited_host": "example.com",
    })
    job = q.view(app)["vacancy"]
    assert orchestration.inspection_target(q, directory, app, job) is None
    assert orchestration.inspection_target(
        q, directory, app, job, respect_cooldown=False
    ) == target
    assert not orchestration.inspect_if_due(q, directory, app, job)
