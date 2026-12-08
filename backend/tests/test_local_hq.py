"""Local HQ acceptance tests: temporary SQLite files, loopback only, no employer writes."""

from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from threading import Thread
from urllib.parse import urlencode

import pytest
from test_application_queue import job, publish, workspace  # noqa: F401

from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.services import local_hq as ui
from hiringcafe_autoapply.services.application_browser import save_observation, vacancy_identity
from hiringcafe_autoapply.services.application_history import effective_history
from hiringcafe_autoapply.services.application_submission import answers, attempts
from hiringcafe_autoapply.services.bridge import PreparationPolicy, set_policy
from hiringcafe_autoapply.services.history_review import identity
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def local(workspace, tmp_path):  # noqa: F811
    q, repo, (vacancies, candidates, applications) = workspace
    # This suite opens real HTTP/CLI queues with the live clock, unlike the
    # deliberately fixed-clock queue unit fixtures. Publish assessments at that clock.
    q.now = datetime.now(UTC)
    settings = Settings(
        _env_file=None,
        database_path=vacancies,
        candidate_database_path=candidates,
        application_database_path=applications,
        orchestration_directory=tmp_path / "orchestration",
        google_cv_document_id="synthetic-master",
        bridge_folder_id="synthetic-folder",
        dry_run=True,
        environment="development",
    )
    return q, repo, settings


def add(q, repo, key, **kwargs):
    vacancy = job(key, score=80, availability="open", **kwargs)
    publish(repo, vacancy, at=q.now, run=key)
    return q.add([key])[0]


def values(settings, app_id, verb, **extra):
    with ui.open_queue(settings) as q:
        app = q.repo.get(app_id)
        vacancy = q.view(app)["vacancy"]
        return {
            "id": str(app_id),
            "action": verb,
            "token": ui.decision_token(q, app, vacancy),
            **extra,
        }


def test_applied_correction_requires_confirmation_and_exact_current_token(local):
    q, repo, settings = local
    app = add(q, repo, "mistaken-applied")
    q.repo.save(
        app.model_copy(
            update={
                "state": State.SUBMITTED,
                "history_status": "previously_submitted",
                "history_reference": "Synthetic mistaken candidate report",
            }
        )
    )
    q.repo.db.commit()
    request = values(settings, app.id, "correct_not_applied", reason="I did not apply")
    with pytest.raises(QueueError, match="Confirm"):
        ui.action(settings, request)
    with pytest.raises(QueueError, match="changed"):
        ui.action(settings, request | {"confirmed": "yes", "token": "a" * 64})
    result = ui.action(settings, request | {"confirmed": "yes"})
    assert "Marked as not applied" in result
    assert q.repo.get(app.id).history_status == "clear"


def observation(q, app):
    vacancy = q.view(app)["vacancy"]
    url = "https://jobs.greenhouse.io/synthetic/jobs/42"
    return save_observation(
        q.repo,
        app.id,
        {
            "vacancy_fingerprint": vacancy_identity(vacancy),
            "availability": "open",
            "form_accessible": True,
            "authentication": "not_observed",
            "title_matches": True,
            "employer_matches": True,
            "destination": url,
            "destination_fingerprint": fingerprint(url),
            "platform": "greenhouse",
            "fields": [],
            "native_submission_forms": [],
            "browser_blockers": [],
        },
    )


def test_candidate_decisions_change_only_exact_application(local):
    q, repo, settings = local
    app = add(q, repo, "candidate-choice")
    current = q.repo.get(app.id)
    vacancy = q.view(current)["vacancy"]
    digest = fingerprint(identity(current, vacancy, effective_history(q.repo, current, vacancy)))
    request = values(settings, app.id, "not_applied", history=digest)
    assert "history saved" in ui.action(settings, request)
    assert q.repo.get(app.id).history_status == "clear"
    with pytest.raises(QueueError, match="changed"):
        ui.action(settings, request)
    assert "Prioritised" in ui.action(settings, values(settings, app.id, "prioritise"))
    assert q.repo.get(app.id).manual_priority == 100
    assert "Declined" in ui.action(settings, values(settings, app.id, "decline"))
    assert q.repo.get(app.id).state == State.WITHDRAWN
    assert not q.repo.get(app.id).approved_version
    assert not attempts(q.repo, app.id)


def test_prepare_uses_real_existing_gate_and_deduplicates(local):
    q, repo, settings = local
    app = add(q, repo, "private-prep")
    q.reconcile(app.id, "clear", "Synthetic candidate confirmation")
    set_policy(
        q.repo,
        PreparationPolicy(
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            application_ids=[app.id],
            evidence_ids=["employment"],
            master_document_id="synthetic-master",
            private_folder_id="synthetic-folder",
            approval_reference="Synthetic test only",
        ),
    )
    # CV preparation deliberately precedes employer-form verification; approval
    # and submission retain their separate form checks.
    assert "queued" in ui.action(settings, values(settings, app.id, "prepare"))
    with pytest.raises(QueueError, match="already requested"):
        ui.action(settings, values(settings, app.id, "prepare"))
    assert q.repo.db.execute("SELECT count(*) FROM orchestration_requests").fetchone()[0] == 1
    assert not q.repo.get(app.id).approved_version


def test_approval_uses_current_fingerprint_and_actual_lifecycle(local, monkeypatch):
    q, repo, settings = local
    app = add(q, repo, "candidate-approval")
    q.reconcile(app.id, "clear", "Synthetic candidate confirmation")
    observation(q, app)
    q.repo.save(
        q.repo.get(app.id).model_copy(
            update={
                "materials_version": 1,
                "materials_fingerprint": "a" * 64,
            }
        )
    )
    q.repo.db.commit()
    monkeypatch.setattr(
        ui, "quality_status", lambda *_: {"outcome": "passed", "fingerprint": "b" * 64}
    )
    snapshot = {"application_id": app.id, "fields": [], "materials_version": 1}
    digest = fingerprint(snapshot)
    result = {
        "blockers": [],
        "snapshot": snapshot,
        "fingerprint": digest,
        "approval_current": False,
    }
    monkeypatch.setattr(ui, "current_review", lambda *args: (result, False))
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_submission.review",
        lambda *args, **kwargs: result,
    )
    with pytest.raises(QueueError, match="no longer current"):
        ui.action(settings, values(settings, app.id, "approve", review="c" * 64, manual="no"))
    assert q.repo.get(app.id).state == State.QUEUED
    assert "approved" in ui.action(
        settings, values(settings, app.id, "approve", review=digest, manual="no")
    )
    assert q.repo.get(app.id).state == State.APPROVED
    assert q.repo.get(app.id).approved_version == 1
    assert not attempts(q.repo, app.id)
    with pytest.raises(QueueError):
        ui.action(settings, values(settings, app.id, "execute", review=digest, manual="no"))
    assert not attempts(q.repo, app.id)
    assert "revoked" in ui.action(settings, values(settings, app.id, "revoke"))
    assert q.repo.get(app.id).state == State.REVIEW


def test_recurring_answer_is_explicit_and_salary_is_not_promoted(local, monkeypatch):
    q, repo, settings = local
    app = add(q, repo, "candidate-answer")
    observation(q, app)
    q.repo.save(
        q.repo.get(app.id).model_copy(
            update={"materials_version": 1, "materials_fingerprint": "a" * 64}
        )
    )
    q.repo.db.commit()
    monkeypatch.setattr(ui, "quality_status", lambda *_: {"outcome": "passed"})
    field = "browser-" + "1" * 20
    salary = "browser-" + "2" * 20
    rows = [
        {
            "id": field,
            "label": "Notice Period",
            "type": "text",
            "category": "personal_confirmation",
        },
        {
            "id": salary,
            "label": "Salary Expectations",
            "type": "text",
            "category": "personal_confirmation",
        },
    ]
    monkeypatch.setattr(ui, "current_review", lambda *args: ({"snapshot": {"fields": rows}}, False))
    with pytest.raises(QueueError, match="recurring"):
        ui.action(
            settings,
            values(settings, app.id, "answer", field=salary, value="35000", remember="yes"),
        )
    ui.action(
        settings, values(settings, app.id, "answer", field=field, value="4 weeks", remember="yes")
    )
    saved = answers(q.repo, app.id)
    assert saved["notice_period"]["scope"] == "recurring"
    assert saved[field]["scope"] == "application"
    assert salary not in saved
    assert not q.repo.get(app.id).approved_version


def test_loopback_authentication_and_csrf(local):
    q, repo, settings = local
    app = add(q, repo, "browser-auth")
    with ui.LocalServer(settings) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(method, path, payload=None, headers=None):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=15)
            try:
                connection.request(method, path, body=payload, headers=headers or {})
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read().decode("utf-8")
            finally:
                connection.close()

        try:
            assert request("GET", "/")[0] == 403
            key = server.bootstrap
            status, headers, _ = request("GET", "/?key=" + key)
            assert status == 303 and "HttpOnly" in headers["Set-Cookie"]
            assert request("GET", "/?key=" + key)[0] == 403
            cookie = headers["Set-Cookie"].split(";")[0]
            authenticated = {"Cookie": cookie}
            status, headers, body = request(
                "GET", "/?tab=opportunities&age=all", headers=authenticated
            )
            assert (
                status == 200
                and "Review opportunity" in body
                and "no-store" in headers["Cache-Control"]
            )
            status, _, body = request("GET", f"/application/{app.id}", headers=authenticated)
            assert status == 200 and "Decline vacancy" in body
            data = values(settings, app.id, "decline", csrf=server.csrf)
            post = authenticated | {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://example.invalid",
            }
            assert request("POST", "/action", urlencode(data), post)[0] == 403
            post["Origin"] = server.origin
            assert request("POST", "/action", urlencode(data | {"csrf": "bad"}), post)[0] == 403
            assert q.repo.get(app.id).state == State.QUEUED
            assert request("POST", "/action", urlencode(data), post)[0] == 303
            assert q.repo.get(app.id).state == State.WITHDRAWN
        finally:
            server.shutdown()
            thread.join(timeout=10)


def test_markup_escapes_untrusted_text_and_rejects_unsafe_links():
    assert ui.safe_link("javascript:alert(1)") is None
    assert ui.safe_link("https://user:pass@example.invalid/") is None
    result = ui.input_field(
        {
            "label": "<script>attack</script>",
            "id": "browser-" + "2" * 20,
            "type": "text",
            "category": "question",
            "requirement": "required",
            "value": "<b>text</b>",
        },
        None,
        "csrf",
        1,
        "a" * 64,
    )
    assert "<script>attack</script>" not in result and "&lt;script&gt;" in result
    assert "<b>text</b>" not in result


def test_protected_employer_has_no_dashboard_actions(local):
    q, repo, settings = local
    vacancy = job("protected-vacancy", score=80, availability="open").model_copy(
        update={"employer": "NCC Group"}
    )
    publish(repo, vacancy, at=q.now, run="protected")
    app = q.add([vacancy.hiringcafe_id])[0]
    before = q.repo.get(app.id)
    assert "NCC Group" not in ui.board(settings, "test", {"tab": ["opportunities"]})
    with pytest.raises(QueueError, match="protected"):
        ui.action(settings, values(settings, app.id, "decline"))
    assert q.repo.get(app.id) == before


@pytest.mark.parametrize("candidate_submission", [False, True])
def test_manual_submission_requires_second_explicit_action(
    local, monkeypatch, candidate_submission
):
    q, repo, settings = local
    app = add(q, repo, "manual-submission")
    q.reconcile(app.id, "clear", "Synthetic candidate confirmation")
    observation(q, app)
    q.repo.save(
        q.repo.get(app.id).model_copy(
            update={"materials_version": 1, "materials_fingerprint": "a" * 64}
        )
    )
    q.repo.db.commit()
    monkeypatch.setattr(
        ui, "quality_status", lambda *_: {"outcome": "passed", "fingerprint": "b" * 64}
    )
    snapshot = {
        "application_id": app.id,
        "fields": [],
        "materials_version": 1,
        "submission_mode": "manual",
    }
    digest = fingerprint(snapshot)

    def exact_review(queue, app_id, *, manual=False):
        assert manual
        return {
            "blockers": [],
            "snapshot": snapshot,
            "fingerprint": digest,
            "approval_current": queue.repo.get(app_id).state == State.APPROVED,
        }

    monkeypatch.setattr(
        ui, "current_review", lambda queue, app_id: (exact_review(queue, app_id, manual=True), True)
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.application_submission.review", exact_review)
    ui.action(settings, values(settings, app.id, "approve", review=digest, manual="yes"))
    assert not attempts(q.repo, app.id)
    with pytest.raises(QueueError, match="disabled"):
        ui.action(settings, values(settings, app.id, "execute", review=digest, manual="yes"))
    production = settings.model_copy(update={"dry_run": False, "environment": "production"})
    ui.action(production, values(production, app.id, "execute", review=digest, manual="yes"))
    pending = attempts(q.repo, app.id)
    assert len(pending) == 1 and pending[0]["state"] == "submission_in_progress"
    assert q.repo.get(app.id).state == State.SUBMITTING
    with pytest.raises(QueueError):
        ui.action(production, values(production, app.id, "execute", review=digest, manual="yes"))
    if candidate_submission:
        with pytest.raises(QueueError, match="Confirm that you submitted"):
            ui.action(
                production,
                values(
                    production,
                    app.id,
                    "confirm_receipt",
                    attempt=pending[0]["attempt_id"],
                    confirmation="candidate_submission",
                ),
            )
    ui.action(
        production,
        values(
            production,
            app.id,
            "confirm_receipt",
            attempt=pending[0]["attempt_id"],
            **(
                {"confirmation": "candidate_submission", "confirmed": "yes"}
                if candidate_submission
                else {"value": "Synthetic candidate-observed employer receipt"}
            ),
        ),
    )
    assert q.repo.get(app.id).state == State.SUBMITTED
    assert attempts(q.repo, app.id)[0]["state"] == "confirmed_submitted"
    assert attempts(q.repo, app.id)[0]["evidence"]["kind"] == (
        "candidate_submission" if candidate_submission else "employer_reference"
    )


def test_interest_grant_is_exact_and_does_not_rotate_existing_policy(local):
    from hiringcafe_autoapply.services.bridge import (
        active_policy_row,
        effective_policy,
        interest_ids,
    )
    from hiringcafe_autoapply.services.private_preparation import stage_batch

    q, repo, settings = local
    base = add(q, repo, "base-permission")
    target = add(q, repo, "new-interest", posted_at=datetime.now(UTC) - timedelta(hours=1))
    other = add(q, repo, "unselected", posted_at=datetime.now(UTC) - timedelta(hours=1))
    policy = PreparationPolicy(
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        application_ids=[base.id],
        evidence_ids=["employment"],
        master_document_id="synthetic-master",
        private_folder_id="synthetic-folder",
        approval_reference="Synthetic existing evidence policy",
    )
    set_policy(q.repo, policy)
    original = active_policy_row(q.repo)
    with ui.open_queue(settings) as queue:
        allowed, selected, digest = ui.policy_context(queue, settings)
    assert target.id not in allowed and not selected
    with pytest.raises(QueueError, match="permission changed"):
        ui.action(settings, values(settings, target.id, "interest", policy="wrong"))
    assert active_policy_row(q.repo) == original
    msg = ui.action(settings, values(settings, target.id, "interest", policy=digest))
    assert "Private preparation authorised" in msg
    assert active_policy_row(q.repo) == original
    effective = effective_policy(q.repo, original)
    assert set(effective.application_ids) == {base.id, target.id}
    assert effective.evidence_ids == policy.evidence_ids
    assert effective.expires_at == policy.expires_at
    assert q.repo.get(target.id).history_status == "unknown"
    assert not q.repo.get(target.id).approved_version
    assert not attempts(q.repo, target.id)
    assert interest_ids(q.repo, original) == {target.id}
    assert "Your input: confirm application history" in ui.board(
        settings, "test", {"tab": ["processing"]}
    )
    with ui.writable_queue(settings) as work:
        assert stage_batch(work, settings, settings.orchestration_directory)["created"] == 0
    q.reconcile(target.id, "clear", "Synthetic confirmation")
    observation(q, target)
    with ui.writable_queue(settings) as work:
        assert stage_batch(work, settings, settings.orchestration_directory)["created"] == 1
        assert stage_batch(work, settings, settings.orchestration_directory)["created"] == 0
    assert q.repo.db.execute("SELECT count(*) FROM orchestration_requests").fetchone()[0] == 1
    assert other.id not in effective.application_ids
    assert not attempts(q.repo, target.id)
    ui.action(settings, values(settings, target.id, "decline"))
    assert q.repo.get(target.id).state == State.WITHDRAWN
    new_id = set_policy(q.repo, policy)
    assert new_id != original[0]
    assert target.id not in effective_policy(q.repo, active_policy_row(q.repo)).application_ids


def test_candidate_employer_link_wakes_runner_and_is_verified_once(local, monkeypatch):
    from hiringcafe_autoapply.services import destination_recovery as recovery
    from hiringcafe_autoapply.services.orchestration import bridge_wake_signature

    q, repo, settings = local
    target = add(
        q,
        repo,
        "direct-employer",
        posted_at=datetime.now(UTC) - timedelta(hours=1),
        hiringcafe_url="https://hiringcafe.com/job/synthetic-direct-employer",
        location="London, UK",
    )
    set_policy(
        q.repo,
        PreparationPolicy(
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            application_ids=[target.id],
            evidence_ids=["employment"],
            master_document_id="synthetic-master",
            private_folder_id="synthetic-folder",
            approval_reference="Synthetic test",
        ),
    )
    with ui.open_queue(settings) as work:
        _, _, token = ui.policy_context(work, settings)
    before = bridge_wake_signature(settings.orchestration_directory)
    ui.action(settings, values(settings, target.id, "interest", policy=token))
    assert bridge_wake_signature(settings.orchestration_directory) != before
    q.reconcile(target.id, "clear", "Synthetic history")
    assert "Verify employer link" in ui.detail(settings, "test", target.id)
    with pytest.raises(QueueError, match="public HTTPS"):
        ui.action(
            settings,
            values(
                settings,
                target.id,
                "employer_link",
                value="https://hiringcafe.com/job/synthetic-direct-employer",
            ),
        )
    url = "https://jobs.example.com/engineer/42"
    before = bridge_wake_signature(settings.orchestration_directory)
    assert "queued" in ui.action(settings, values(settings, target.id, "employer_link", value=url))
    assert bridge_wake_signature(settings.orchestration_directory) != before
    assert (
        recovery.candidate_status(settings.orchestration_directory, target.id)["status"]
        == "pending"
    )
    assert not recovery.recovery_plan(q, settings.orchestration_directory)["offers"]
    with pytest.raises(QueueError, match="already queued"):
        ui.action(settings, values(settings, target.id, "employer_link", value=url))
    calls = []

    def verify(job, candidate, **kwargs):
        calls.append(str(candidate.url))
        return {
            "title_matches": True,
            "employer_matches": True,
            "requisition": "unverified",
            "availability": "open",
            "form_accessible": True,
            "authentication": "not_observed",
            "destination": str(candidate.url),
            "destination_fingerprint": fingerprint(str(candidate.url)),
            "platform": "generic",
            "fields": [],
            "browser_blockers": [],
        }

    monkeypatch.setattr(recovery, "inspect_browser", verify)
    with ui.writable_queue(settings) as work:
        count, result = recovery.consume_candidates(work, settings, limit=2)
        assert count == 1 and result == [
            {"application_id": target.id, "status": "verified_handoff_staged"}
        ]
        assert recovery.consume_candidates(work, settings, limit=2) == (0, [])
    assert calls == [url]
    assert (settings.orchestration_directory / "destinations" / f"{target.id}.json").exists()
    assert not attempts(q.repo, target.id)
    assert not q.repo.get(target.id).approved_version


def test_runner_staleness_and_missing_registration_are_explicit(local):
    q, repo, settings = local
    now = datetime.now(UTC)
    assert ui.runner_stale({}, now)
    assert ui.runner_stale({"finished_at": (now - timedelta(minutes=16)).isoformat()}, now)
    assert not ui.runner_stale({"finished_at": (now - timedelta(minutes=5)).isoformat()}, now)
    app = add(q, repo, "missing-registration")
    assert "not yet tailored" in ui.processing_label(app, q.view(app), "awaiting_claim", None, [])
    assert "no registered CV" in ui.processing_label(app, q.view(app), "completed", None, [])
    assert "not reported a recent completed cycle" in ui.board(settings, "test", {})


def test_worker_conflicts_are_scoped_and_completion_releases_lock():
    import json
    import sqlite3
    from types import SimpleNamespace

    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE orchestration_requests(request_id TEXT, payload TEXT);
        CREATE TABLE bridge_dispatches(request_id TEXT, fence INTEGER, payload TEXT, status TEXT);
        CREATE TABLE orchestration_responses(request_id TEXT, status TEXT);
        CREATE TABLE retired_native_reservations(orchestration_request_id TEXT);
    """)
    q = SimpleNamespace(repo=SimpleNamespace(db=db))
    db.execute(
        "INSERT INTO orchestration_requests VALUES (?,?)",
        ("req", json.dumps({"application_id": 41})),
    )
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    def payload(expiry):
        return json.dumps({"claim_nonce": "fixture", "lease_expires_at": expiry})

    db.execute(
        "INSERT INTO bridge_dispatches VALUES (?,?,?,?)", ("req", 1, payload(future), "published")
    )
    assert ui.active_claim(q, 41)
    assert not ui.active_claim(q, 42)
    for operation in ("answer", "history", "decline", "approve", "execute"):
        with pytest.raises(QueueError, match="worker"):
            ui.require_worker_action(q, 41, operation)
    for operation in ("priority", "revoke", "confirm_receipt", "review"):
        ui.require_worker_action(q, 41, operation)
    db.execute(
        "INSERT INTO bridge_dispatches VALUES (?,?,?,?)", ("req", 2, payload(old), "published")
    )
    assert not ui.active_claim(q, 41)  # Older live fence cannot retain ownership.
    db.execute("UPDATE bridge_dispatches SET payload=? WHERE fence=2", (payload(future),))
    db.execute("INSERT INTO orchestration_responses VALUES (?,?)", ("req", "completed"))
    assert not ui.active_claim(q, 41)
    db.execute("DELETE FROM orchestration_responses")
    db.execute("INSERT INTO retired_native_reservations VALUES (?)", ("req",))
    assert not ui.active_claim(q, 41)
    db.close()


def test_successful_candidate_action_wakes_existing_runner_without_replay(local, monkeypatch):
    _, _, settings = local
    calls = []
    monkeypatch.setattr(ui, "perform_action", lambda *_: calls.append("saved") or "saved")
    assert ui.action(settings, {"id": "41", "action": "answer"}) == "saved"
    signal = settings.orchestration_directory / "worker-bridge-wake" / "candidate-action-41.json"
    assert signal.is_file()
    assert calls == ["saved"]

    def reject(*_):
        raise QueueError("stale application")

    monkeypatch.setattr(ui, "perform_action", reject)
    original = signal.read_bytes()
    with pytest.raises(QueueError):
        ui.action(settings, {"id": "41", "action": "approve"})
    assert signal.read_bytes() == original


@pytest.mark.parametrize("blocked", [False, True])
def test_interest_automatically_resolves_verifies_and_gates_one_cv_request(
    local, monkeypatch, blocked
):
    from hiringcafe_autoapply.services import destination_recovery as recovery
    from hiringcafe_autoapply.services.application_browser import latest_observation
    from hiringcafe_autoapply.services.private_preparation import stage_batch

    q, repo, settings = local
    app = add(
        q,
        repo,
        "automatic-employer",
        posted_at=datetime.now(UTC) - timedelta(hours=1),
        hiringcafe_url="https://hiringcafe.com/job/synthetic-automatic-employer",
        location="London, UK",
    )
    set_policy(
        q.repo,
        PreparationPolicy(
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            application_ids=[app.id],
            evidence_ids=["employment"],
            master_document_id="synthetic-master",
            private_folder_id="synthetic-folder",
            approval_reference="Synthetic consent policy",
        ),
    )
    with ui.open_queue(settings) as work:
        _, _, token = ui.policy_context(work, settings)
    ui.action(settings, values(settings, app.id, "interest", policy=token))
    q.reconcile(app.id, "clear", "Synthetic candidate history")
    url = "https://example.bamboohr.com/careers/42"
    checks = []

    def inspect(job, candidate, **_):
        checks.append(str(candidate.url))
        return {
            "title_matches": True,
            "employer_matches": True,
            "requisition": "unverified",
            "availability": "unknown" if blocked else "open",
            "form_accessible": not blocked,
            "authentication": "required" if blocked else "not_observed",
            "platform": "bamboohr",
            "fields": [],
            "destination": url,
            "destination_fingerprint": fingerprint(url),
            "browser_blockers": ["manual_authentication_required"] if blocked else [],
        }

    monkeypatch.setattr(recovery, "inspect_browser", inspect)
    with ui.writable_queue(settings) as work:
        before = stage_batch(work, settings, settings.orchestration_directory)
        assert before["created"] == 1  # Private CV work precedes employer form checks.
        found = recovery.resolve_direct_candidates(
            work, settings, fetch=lambda _: {"status": "found", "url": url}
        )
        assert found["staged"] == 1
        count, result = recovery.consume_candidates(work, settings, limit=2)
        assert count == 1
        expected = "manual_review_required" if blocked else "verified_handoff_staged"
        assert result == [{"application_id": app.id, "status": expected}]
        observed = latest_observation(work.repo, app.id)
        assert observed["availability"] == ("unknown" if blocked else "open")
        if blocked:
            progress = recovery.verification_progress(work, settings, app.id, set())
            assert progress["phase"] == "manual_review"
        first = stage_batch(work, settings, settings.orchestration_directory)
        assert first["created"] == 0, first  # The existing CV request must not duplicate.
        assert stage_batch(work, settings, settings.orchestration_directory)["created"] == 0
        assert recovery.consume_candidates(work, settings, limit=2) == (0, [])
        assert not attempts(work.repo, app.id)
        assert not work.repo.get(app.id).approved_version
    assert checks == [url]
