import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services.destination_recovery import attempt_record
from hiringcafe_autoapply.services.private_preparation import eligibility_reason, stage_batch


def fixture_view(i=1):
    app = SimpleNamespace(id=i, state=State.QUEUED, materials_version=None, history_status="clear")
    job = SimpleNamespace(
        availability="unknown",
        employer="Example employer",
        title="Python engineer",
        description="Python tests",
        posted_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    return {
        "application": app,
        "vacancy": job,
        "issues": ["vacancy_unknown"],
        "employer_availability": None,
    }


def observation():
    return {
        "fingerprint": "observation",
        "availability": "open",
        "form_accessible": True,
        "authentication": "not_observed",
        "fields": [],
    }


def test_public_open_vacancy_does_not_require_submission_compatible_form():
    view, obs = fixture_view(), observation()
    obs["form_accessible"] = False
    obs["authentication"] = "required"
    assert eligibility_reason(view, {1}, set(), obs) is None


def test_automatic_preparation_uses_opportunity_without_employer_confirmation():
    view, obs = fixture_view(), observation()
    assert eligibility_reason(view, {1}, set(), None) is None
    assert eligibility_reason(view, {1}, {1}, obs) == "materials_or_preparation_exists"
    assert eligibility_reason(view, set(), set(), obs) == "outside_policy"
    view["application"].history_status = "unknown"
    assert eligibility_reason(view, {1}, set(), obs) == "eligibility_unverified"
    view["application"].history_status = "clear"
    view["vacancy"].availability = "closed"
    assert eligibility_reason(view, {1}, set(), None) == "vacancy_closed"
    view["vacancy"].availability = "unknown"
    view["vacancy"].title = None
    assert eligibility_reason(view, {1}, set(), None) == "vacancy_identity_missing"
    view["vacancy"].title = "Python engineer"
    view["vacancy"].description = None
    assert eligibility_reason(view, {1}, set(), None) == "description_missing"
    view["vacancy"].description = "Python tests"
    obs["fields"] = [{"label": "Record a video explaining your interest"}]
    assert eligibility_reason(view, {1}, set(), obs) == "recorded_video_requires_review"


def test_private_policy_ignores_unknown_employer_availability(monkeypatch):
    from hiringcafe_autoapply.services.bridge import policy_for

    stamp = datetime.now(UTC)
    policy = SimpleNamespace(
        expires_at=stamp + timedelta(hours=1),
        application_ids={410},
        master_document_id="master",
        private_folder_id="folder",
        evidence_ids={"project"},
    )
    app = SimpleNamespace(id=410, state=State.QUEUED)
    view = {
        "vacancy": SimpleNamespace(description="Python tests", availability="unknown"),
        "issues": ["vacancy_unknown"],
    }
    repo = SimpleNamespace(
        db=SimpleNamespace(execute=lambda _sql: SimpleNamespace(fetchone=lambda: (9, "{}"))),
        get=lambda _app_id: app,
    )
    queue = SimpleNamespace(repo=repo, view=lambda _app: view)
    settings = SimpleNamespace(google_cv_document_id="master", bridge_folder_id="folder")
    request = SimpleNamespace(
        application_id=410,
        payload={
            "preparation": {
                "vacancy": {"description": "Python tests"},
                "evidence": [{"id": "project"}],
            }
        },
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.bridge.effective_policy", lambda *_args: policy
    )
    assert policy_for(queue, settings, request) == (9, policy)


def test_batch_counts_existing_daily_requests_and_stages_only_one(monkeypatch, tmp_path):
    stamp = datetime.now(UTC)
    policy = {
        "expires_at": (stamp + timedelta(hours=1)).isoformat(),
        "application_ids": [1, 2, 3],
        "evidence_ids": ["project"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "fixture",
    }
    body = {
        "version": 1,
        "kind": "preparation",
        "application_id": 1,
        "hiringcafe_id": "fixture",
        "payload": {},
    }
    request = OrchestrationRequest(
        **body,
        request_id=fingerprint(body),
        request_fingerprint=fingerprint(body),
        created_at=stamp,
    )
    db = SimpleNamespace(
        execute=lambda sql: (
            SimpleNamespace(fetchone=lambda: (9, json.dumps(policy)))
            if "bridge_policies" in sql
            else []
            if "application_events" in sql
            else [(request.model_dump_json(),)]
        )
    )
    queue = SimpleNamespace(
        repo=SimpleNamespace(db=db),
        queue=lambda: [fixture_view(i) for i in range(1, 4)],
        preparation_request=lambda *args: SimpleNamespace(model_dump=lambda **_: {}),
    )
    settings = SimpleNamespace(
        google_cv_document_id="master", bridge_folder_id="folder", timezone="Europe/London"
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.latest_observation",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.policy_for", lambda *args: (9, policy)
    )
    calls = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.issue_request",
        lambda repo, directory, app, kind, payload: (
            calls.append(app.id) or (1, SimpleNamespace(request_id="new"))
        ),
    )
    result = stage_batch(queue, settings, tmp_path, limit=2, timestamp=stamp)
    assert calls == [2]
    assert result["created"] == 1
    assert result["already_created_today"] == 1


def test_failed_employer_recovery_does_not_consume_two_preparation_slots(
    monkeypatch, tmp_path
):
    stamp = datetime.now(UTC)
    policy = {
        "expires_at": (stamp + timedelta(hours=1)).isoformat(),
        "application_ids": [1, 2],
        "evidence_ids": ["project"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "fixture",
    }
    attempt_record(
        tmp_path,
        {"application_id": 1, "hiringcafe_id": "job-1", "employer": "Example", "title": "Role"},
        "no_verified_destination",
    )
    db = SimpleNamespace(
        execute=lambda sql: (
            SimpleNamespace(fetchone=lambda: (9, json.dumps(policy)))
            if "bridge_policies" in sql
            else []
        )
    )
    queue = SimpleNamespace(
        repo=SimpleNamespace(db=db),
        queue=lambda: [fixture_view(1), fixture_view(2)],
        preparation_request=lambda *args: SimpleNamespace(model_dump=lambda **_: {}),
    )
    settings = SimpleNamespace(
        google_cv_document_id="master", bridge_folder_id="folder", timezone="Europe/London"
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.latest_observation",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.policy_for", lambda *args: (9, policy)
    )
    staged = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.issue_request",
        lambda repo, directory, app, kind, payload: (
            staged.append(app.id) or (1, SimpleNamespace(request_id=str(app.id)))
        ),
    )
    result = stage_batch(queue, settings, tmp_path, limit=2, timestamp=stamp)
    assert result["created"] == 2
    assert staged == [1, 2]


@pytest.mark.parametrize("selected_old", [False, True])
def test_freshness_reserves_capacity_for_unresolved_fresh_and_blocks_old(
    monkeypatch, tmp_path, selected_old
):
    stamp = datetime.now(UTC)
    views = [fixture_view(i) for i in range(1, 5)]
    for v, age in zip(views, (10, 48, 300, 2), strict=True):
        v["vacancy"].posted_at = stamp - timedelta(hours=age)
    views[0]["application"].history_status = "unknown"
    views[3]["vacancy"].posted_at = None
    policy = {
        "expires_at": (stamp + timedelta(hours=1)).isoformat(),
        "application_ids": [1, 2, 3, 4],
        "evidence_ids": ["project"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "fixture",
    }
    db = SimpleNamespace(
        execute=lambda sql: (
            SimpleNamespace(fetchone=lambda: (9, json.dumps(policy)))
            if "bridge_policies" in sql
            else []
        )
    )
    q = SimpleNamespace(
        repo=SimpleNamespace(db=db),
        queue=lambda: list(reversed(views)),
        preparation_request=lambda *args: SimpleNamespace(model_dump=lambda **_: {}),
    )
    settings = SimpleNamespace(
        google_cv_document_id="master", bridge_folder_id="folder", timezone="Europe/London"
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.latest_observation",
        lambda *args: None,
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.policy_for", lambda *args: (9, policy)
    )
    calls = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.issue_request",
        lambda repo, directory, app, kind, payload: (
            calls.append(app.id) or (1, SimpleNamespace(request_id=str(app.id)))
        ),
    )
    if selected_old:
        monkeypatch.setattr(
            "hiringcafe_autoapply.services.private_preparation.interest_ids",
            lambda *args: {3},
        )
        assert stage_batch(q, settings, tmp_path, timestamp=stamp)["created"] == 1
        assert calls == [3]
        return
    assert stage_batch(q, settings, tmp_path, timestamp=stamp)["created"] == 0
    views[0]["application"].history_status = "clear"
    assert stage_batch(q, settings, tmp_path, timestamp=stamp)["created"] == 1
    assert calls == [1]
    views[0]["application"].materials_version = 1
    assert stage_batch(q, settings, tmp_path, timestamp=stamp)["created"] == 1
    assert calls == [1, 2]
