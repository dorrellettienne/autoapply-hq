"""Selection is a read-only hint, not an authorisation or lease."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.services.worker_selection import eligibility
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def offer():
    t = datetime.now(UTC)
    request = SimpleNamespace(
        kind="preparation",
        application_id=87,
        hiringcafe_id="fixture",
        payload={"expected_version": 0, "preparation": {"request_id": "source"}},
        created_at=t,
    )
    dispatch = {
        "version": 2,
        "worker": "hosted-chatgpt",
        "claim_nonce": None,
        "expires_at": (t + timedelta(hours=1)).isoformat(),
        "policy_id": 9,
    }
    app = SimpleNamespace(id=87, state=State.QUEUED, history_status="clear", materials_version=None)
    job = SimpleNamespace(hiringcafe_id="fixture", employer="Example", availability="open")
    view = {"vacancy": job, "issues": [], "effective_score": 77}
    queue = SimpleNamespace(repo=SimpleNamespace(get=lambda _: app), view=lambda _: view)
    return queue, SimpleNamespace(google_cv_document_id="master"), request, dispatch, t, app, job


def test_preparation_eligibility_is_policy_and_copy_bound(offer, monkeypatch):
    queue, settings, request, dispatch, t, app, job = offer
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.policy_for", lambda *args: (9, None)
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.get_native",
        lambda *args: {
            "source_request_id": "source",
            "copy": {"document_id": "private-copy"},
        },
    )
    assert eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) is None
    dispatch["policy_id"] = 8
    assert eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) == "policy_changed"
    dispatch["policy_id"] = 9
    app.materials_version = 1
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t)
        == "materials_version_changed"
    )
    app.materials_version = None
    monkeypatch.setattr("hiringcafe_autoapply.services.worker_selection.protected", lambda _: True)
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) == "protected_employer"
    )


def test_expired_and_wrong_worker_never_selected(offer):
    queue, settings, request, dispatch, t, *_ = offer
    assert (
        eligibility(queue, settings, request, dispatch, "another-worker", t)
        == "wrong_worker_or_protocol"
    )
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t + timedelta(hours=2))
        == "not_claimable"
    )


def test_terminal_preparation_does_not_block_later_offer(tmp_path, monkeypatch):
    import sqlite3

    from hiringcafe_autoapply.services.bridge import reserve_dispatch
    from hiringcafe_autoapply.services.cv_handoff import path
    from hiringcafe_autoapply.services.orchestration import issue_request, safe_write
    from hiringcafe_autoapply.services.worker_selection import select_offers
    from hiringcafe_autoapply.storage.application_repository import (
        APPLICATION_SCHEMA,
        ApplicationRepository,
    )

    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        repo = ApplicationRepository(db)
        settings = SimpleNamespace(orchestration_directory=tmp_path)
        queue = SimpleNamespace(
            repo=repo,
            view=lambda _: {"effective_score": 80, "vacancy": SimpleNamespace()},
        )
        offers = []
        for key in ("first", "second"):
            app = repo.create(key, State.QUEUED, None)
            _, request = issue_request(repo, tmp_path, app, "preparation", {})
            dispatch = reserve_dispatch(repo, request, "hosted-chatgpt", 2, hourly=True)
            offers.append((request, dispatch))
        db.execute("UPDATE bridge_dispatches SET status='published'")
        # Isolate ordering/recovery from the separately tested policy checks.
        monkeypatch.setattr(
            "hiringcafe_autoapply.services.worker_selection.eligibility", lambda *a, **k: None
        )
        stamp = datetime.now(UTC)
        before = select_offers(queue, settings, "hosted-chatgpt", stamp)
        assert len(before["offers"]) == 2
        first = before["offers"][0]
        safe_write(
            path(settings, first["dispatch_id"], "receipts"),
            {
                "status": "review_required",
                "reason": "cv_context_changed",
                "request_id": first["request_id"],
                "dispatch_id": first["dispatch_id"],
            },
        )
        after = select_offers(queue, settings, "hosted-chatgpt", stamp)
        assert after["offers"] == before["offers"][1:]
        assert after["excluded"] == {"preparation_recovery_required": 1}
        recovery = select_offers(queue, settings, "hosted-chatgpt", stamp, True)
        assert recovery["offers"] == before["offers"]


def test_current_assessment_and_stale_vacancy_are_skipped(offer, monkeypatch):
    queue, settings, request, dispatch, t, *_ = offer
    request.kind = "suitability"
    request.payload = {"vacancy_fingerprint": fingerprint({"description": "old"})}
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t)
        == "assessment_already_current"
    )
    original = queue.view(None)
    queue.view = lambda _: original | {"effective_score": None}
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.vacancy_payload",
        lambda _: {"description": "new"},
    )
    assert eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) == "stale_vacancy"


def test_screening_scope_ignores_board_url_only():
    from hiringcafe_autoapply.services.orchestration import screening_scope

    payload = {
        "vacancy": {"title": "QA Engineer", "description": "Testing", "hiringcafe_url": "old"},
        "browser_fingerprint": "form",
        "questions": [{"id": "q", "prompt": "Summary", "required": True}],
    }
    new_link = payload | {"vacancy": payload["vacancy"] | {"hiringcafe_url": "new"}}
    assert screening_scope(payload) == screening_scope(new_link)
    changed = payload | {"vacancy": payload["vacancy"] | {"description": "Different duties"}}
    assert screening_scope(payload) != screening_scope(changed)
    assert screening_scope(payload) != screening_scope(payload | {"browser_fingerprint": "new"})
    assert screening_scope(payload) != screening_scope(payload | {"evidence": ["new"]})


def test_screening_requires_current_substantive_vacancy(offer, monkeypatch):
    queue, settings, request, dispatch, t, *_ = offer
    request.kind = "screening"
    request.payload = {
        "vacancy": {"description": "Old description", "hiringcafe_url": "old"},
        "browser_fingerprint": "form",
        "questions": [{"id": "q", "prompt": "Summary", "required": True}],
    }
    original = queue.view(None)
    queue.view = lambda _: original | {"employer_availability": True}
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.vacancy_payload",
        lambda _: {"description": "Current description", "hiringcafe_url": "new"},
    )
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t)
        == "stale_screening_vacancy"
    )
    request.payload["vacancy"]["description"] = "Current description"
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.latest_observation",
        lambda *args: {"fingerprint": "form"},
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.screening_questions",
        lambda *args: request.payload["questions"],
    )
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t)
        == "screening_evidence_missing"
    )
    request.payload["screening_evidence_version"] = 1
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.screening_evidence.validate_screening_context",
        lambda *args: {},
    )
    assert eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) is None


def test_suitability_evidence_policy_mismatch_is_excluded_before_dispatch(offer, monkeypatch):
    queue, settings, request, dispatch, t, *_ = offer
    request.kind = "suitability"
    vacancy = {"description": "Current role", "hiringcafe_url": "https://example.test/job"}
    request.payload = {"vacancy_fingerprint": fingerprint(vacancy)}
    original_view = queue.view
    queue.view = lambda _: original_view(None) | {"effective_score": None}
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.vacancy_payload",
        lambda _: vacancy,
    )

    def blocked(*_):
        raise QueueError("Current candidate evidence policy does not cover this request")

    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.candidate_evidence_policy",
        blocked,
    )
    assert (
        eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t)
        == "suitability_evidence_policy_blocked"
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.candidate_evidence_policy",
        lambda *args: (("active", "{}"), object()),
    )
    assert eligibility(queue, settings, request, dispatch, "hosted-chatgpt", t) is None


def test_candidate_evidence_policy_checks_expiry_scope_and_destination(monkeypatch):
    from hiringcafe_autoapply.services.bridge import candidate_evidence_policy

    timestamp = datetime.now(UTC)
    row = (3, "{}")
    policy = SimpleNamespace(
        expires_at=timestamp + timedelta(days=1),
        application_ids=[87],
        master_document_id="master",
        private_folder_id="folder",
    )
    queue = SimpleNamespace(repo=object())
    settings = SimpleNamespace(google_cv_document_id="master", bridge_folder_id="folder")
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.active_policy_row", lambda _: row)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.effective_policy", lambda *_: policy)
    assert candidate_evidence_policy(queue, settings, 87, timestamp) == (row, policy)

    blocked = [
        policy.model_copy(update={"expires_at": timestamp})
        if hasattr(policy, "model_copy")
        else SimpleNamespace(**(vars(policy) | {"expires_at": timestamp})),
        SimpleNamespace(**(vars(policy) | {"application_ids": [88]})),
        SimpleNamespace(**(vars(policy) | {"master_document_id": "other"})),
        SimpleNamespace(**(vars(policy) | {"private_folder_id": "other"})),
    ]
    for candidate in blocked:
        monkeypatch.setattr(
            "hiringcafe_autoapply.services.bridge.effective_policy",
            lambda *_, candidate=candidate: candidate,
        )
        with pytest.raises(QueueError):
            candidate_evidence_policy(queue, settings, 87, timestamp)

    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.active_policy_row", lambda _: None)
    with pytest.raises(QueueError, match="unavailable"):
        candidate_evidence_policy(queue, settings, 87, timestamp)


def test_precomputed_suitability_policy_scope_avoids_repeated_lookup(offer, monkeypatch):
    queue, settings, request, dispatch, t, *_ = offer
    request.kind = "suitability"
    vacancy = {"description": "Current role", "hiringcafe_url": "https://example.test/job"}
    request.payload = {"vacancy_fingerprint": fingerprint(vacancy)}
    original_view = queue.view
    queue.view = lambda _: original_view(None) | {"effective_score": None}
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.vacancy_payload",
        lambda _: vacancy,
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_selection.candidate_evidence_policy",
        lambda *_: pytest.fail("Per-request policy scan was repeated"),
    )
    assert (
        eligibility(
            queue,
            settings,
            request,
            dispatch,
            "hosted-chatgpt",
            t,
            candidate_application_ids=frozenset({87}),
        )
        is None
    )
    assert (
        eligibility(
            queue,
            settings,
            request,
            dispatch,
            "hosted-chatgpt",
            t,
            candidate_application_ids=frozenset(),
        )
        == "suitability_evidence_policy_blocked"
    )
