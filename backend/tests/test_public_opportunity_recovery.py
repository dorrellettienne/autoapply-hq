"""Public opportunity verification must not require private preparation consent."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services import destination_recovery as recovery
from hiringcafe_autoapply.services import employer_recovery_budget as budget
from hiringcafe_autoapply.services import orchestration
from hiringcafe_autoapply.services.orchestration import read_json, safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError


def public_queue():
    app = SimpleNamespace(id=7, hiringcafe_id="public-fixture", materials_version=None)
    job = SimpleNamespace(
        employer="Example",
        title="Support Engineer",
        location="London",
        posted_at="2026-12-04",
        description="Support customers with software issues.",
        hiringcafe_id=app.hiringcafe_id,
        availability="unknown",
        canonical_application_url=None,
        application_url=None,
        hiringcafe_url="https://hiringcafe.com/job/public-fixture",
    )
    view = {
        "application": app,
        "vacancy": job,
        "effective_score": 70,
        "employer_availability": None,
        "issues": [],
    }
    queue = SimpleNamespace(
        repo=SimpleNamespace(get=lambda _: app), view=lambda _: view, queue=lambda: [view]
    )
    return queue, app, job


def test_public_link_stages_without_granting_private_interest(tmp_path, monkeypatch):
    queue, app, job = public_queue()
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(
        recovery, "recovery_plan", lambda *_a, **_k: {"offers": [{"application_id": app.id}]}
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.active_policy_row", lambda _: None)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.interest_ids", lambda *_: set())
    url = "https://jobs.example.com/support"
    with pytest.raises(QueueError, match="Interested"):
        recovery.stage_candidate(queue, settings, app.id, url)
    recovery.stage_public_link(queue, settings, app.id, url)
    record = recovery.candidate_status(tmp_path, app.id)
    assert record["status"] == "pending"
    assert record["candidate"]["reference"] == job.hiringcafe_url
    assert record["candidate"]["url"] == url
    assert record["identity"] == recovery.recovery_identity(job)
    assert app.materials_version is None
    with pytest.raises(QueueError, match="queued"):
        recovery.stage_public_link(queue, settings, app.id, url)


def test_direct_resolution_includes_unselected_and_survives_restart(tmp_path, monkeypatch):
    queue, app, _ = public_queue()
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    offer = {"application_id": app.id}
    monkeypatch.setattr(recovery, "selected_applications", lambda _: set())
    monkeypatch.setattr(recovery, "recovery_plan", lambda *_a, **_k: {"offers": [offer]})
    calls = []
    result = recovery.resolve_direct_candidates(
        queue, settings, fetch=lambda _: calls.append(app.id) or {"status": "no_direct_link"}
    )
    assert result["attempted"] == 1 and calls == [7]
    # Global cadence elapsed, but this failed row remains in its per-row cooldown.
    path = tmp_path / "public-detail-recovery" / "employer-links.json"
    safe_write(path, result | {"next_due": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()})
    result = recovery.resolve_direct_candidates(
        queue, settings, fetch=lambda _: pytest.fail("Repeated failed row after restart")
    )
    assert result["attempted"] == 0


def test_direct_resolution_queues_exact_public_destination_for_unselected(tmp_path, monkeypatch):
    queue, app, _ = public_queue()
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(recovery, "selected_applications", lambda _: set())
    monkeypatch.setattr(
        recovery, "recovery_plan", lambda *_a, **_k: {"offers": [{"application_id": app.id}]}
    )
    result = recovery.resolve_direct_candidates(
        queue,
        settings,
        fetch=lambda _: {"status": "direct_destination", "url": "https://jobs.example.com/support"},
    )
    assert result["staged"] == 1
    assert recovery.candidate_status(tmp_path, app.id)["status"] == "pending"


def test_hosted_recovery_reserves_unselected_with_existing_hourly_limit(tmp_path, monkeypatch):
    queue, _, _ = public_queue()
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(budget, "open_queue", lambda _: nullcontext(queue))
    monkeypatch.setattr(recovery, "selected_applications", lambda _: set())
    monkeypatch.setattr(
        budget,
        "recovery_plan",
        lambda *_a, **_k: {"offers": [{"application_id": i} for i in (7, 8, 9)], "counts": {}},
    )
    monkeypatch.setattr(budget, "latest_observation", lambda *_: None)
    monkeypatch.setattr(budget, "inspection_target", lambda *_: None)
    result = budget.hosted(settings)
    assert [r["application_id"] for r in result["offers"]] == [7, 8]
    assert result["remaining"] == 0
    assert budget.hosted(settings)["reserved"] == 0
    assert (
        len(read_json(tmp_path / "employer-recovery-budget" / "reservations.json")["reservations"])
        == 2
    )


def test_unselected_evidenced_route_verifies_during_partial_discovery(tmp_path, monkeypatch):
    queue, app, _ = public_queue()
    monkeypatch.setattr(recovery, "selected_applications", lambda _: set())
    monkeypatch.setattr(
        recovery, "recovery_plan", lambda *_a, **_k: {"offers": [{"application_id": app.id}]}
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.local_hq.active_claim", lambda *_: None)
    monkeypatch.setattr(orchestration, "inspection_target", lambda *_: object())
    monkeypatch.setattr(orchestration, "latest_observation", lambda *_: None)
    assert [
        v["application"].id
        for v in orchestration.inspection_queue(queue, tmp_path, discovery_failed=True)
    ] == [7]


def test_missing_optional_posting_date_does_not_block_public_identity():
    _, _, job = public_queue()
    job.posted_at = None
    assert recovery.duplicate_key(job) is None
    original = recovery.recovery_identity(job)
    assert original
    job.title = "Different role"
    assert recovery.recovery_identity(job) != original
    job.title = "Support Engineer"
    job.description = "Key Responsibilities"
    assert recovery.recovery_identity(job) is None
    job.description = "Support customers with software issues."
    job.hiringcafe_id = None
    assert recovery.recovery_identity(job) is None
