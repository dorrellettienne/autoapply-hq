"""Phase 1 acceptance through temporary SQLite stores and synthetic identities."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_application_queue import job, publish, workspace  # noqa: F401
from test_local_hq import local  # noqa: F401

from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services import hq, hq_read, hq_transport
from hiringcafe_autoapply.services.hq_scope import employer_allowed


def test_cover_letter_is_visible_without_becoming_a_text_answer_or_approval():
    import base64

    from hiringcafe_autoapply.services.local_hq import answerable_fields, missing_candidate_fields

    app = SimpleNamespace(materials_version=1)
    field = {
        "id": "letter",
        "label": "Cover Letter",
        "type": "file",
        "category": "cover_letter",
        "requirement": "required",
        "value": None,
    }
    review = {"snapshot": {"fields": [field]}}
    assert answerable_fields(app, review) == [field]
    assert missing_candidate_fields(app, review) == []
    assert hq_read.review_blocker_label("required_field_unresolved:letter", app, review) == (
        "required_cover_letter_missing"
    )
    assert hq_read.cover_letter_field(field, None)["draft_pdf_base64"] is None
    draft = hq_read.cover_letter_field(field, "Dear hiring team,\n\nSupported synthetic draft.")
    assert base64.b64decode(draft["draft_pdf_base64"]).startswith(b"%PDF-")
    assert draft["value"] is None  # A draft is never an approved upload.


@pytest.mark.parametrize(
    "status,stage",
    [
        ("previously_submitted", "confirmed_submission"),
        ("submission_unverified", "submission_uncertain"),
    ],
)
def test_manual_outcome_projects_actual_history_and_prevents_clearance(local, status, stage):  # noqa: F811
    from hiringcafe_autoapply.storage.application_repository import QueueError

    queue, jobs, settings = local
    publish(jobs, job("manual-outcome", score=80, availability="open"), at=queue.now)
    app = queue.add(["manual-outcome"])[0]
    queue.reconcile(app.id, "clear", "Candidate previously confirmed no application")
    queue.reconcile(app.id, status, "Candidate reports manual application: synthetic receipt")
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert row["stage"] == stage
    assert not row["review_ready"] and row["approval"] == "none"
    assert queue.repo.db.execute("SELECT COUNT(*) FROM submission_attempts").fetchone()[0] == 0
    with pytest.raises(QueueError, match="cannot be cleared"):
        queue.reconcile(app.id, "clear", "Attempt to retry")


def test_uncertain_manual_outcome_can_be_confirmed_without_another_submission(local):  # noqa: F811
    queue, jobs, settings = local
    publish(jobs, job("manual-confirmation", score=80, availability="open"), at=queue.now)
    app = queue.add(["manual-confirmation"])[0]
    queue.reconcile(app.id, "submission_unverified", "Candidate attempted submission")
    [uncertain] = hq_read.projection(settings, now=queue.now)["applications"]
    assert uncertain["stage"] == "submission_uncertain"
    queue.reconcile(app.id, "previously_submitted", "Candidate confirms employer receipt ABC")
    [confirmed] = hq_read.projection(settings, now=queue.now)["applications"]
    assert confirmed["submission"] == "confirmed"
    assert confirmed["stage"] == "confirmed_submission"
    assert confirmed["workflow_group"] == "applied"
    assert not confirmed["review_ready"] and confirmed["approval"] == "none"
    assert queue.repo.db.execute("SELECT COUNT(*) FROM submission_attempts").fetchone()[0] == 0


@pytest.mark.parametrize("state", [State.WITHDRAWN, State.MATERIALS_READY])
def test_invalid_preparation_has_specific_projection_blocker(local, monkeypatch, state):  # noqa: F811
    from hiringcafe_autoapply.models.application import PreparationRequest

    queue, jobs, settings = local
    publish(jobs, job("legacy", score=80, availability="open"), at=queue.now)
    app = queue.add(["legacy"])[0]
    with queue.repo.db:
        app.state = state
        app.history_status = "clear"
        app.materials_version = 1
        queue.repo.save(app)
    monkeypatch.setattr(
        hq_read, "load_materials", lambda *_: ("digest", SimpleNamespace(source_request_id="old"))
    )

    def invalid_request(*_):
        return PreparationRequest.model_validate({})

    monkeypatch.setattr(type(queue), "load_request", invalid_request)
    monkeypatch.setattr(hq_read, "current_review", lambda *_: ({"blockers": []}, False))
    monkeypatch.setattr(hq_read, "missing_candidate_fields", lambda *_: [])
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert "preparation_record_requires_revalidation" in row["blockers"]
    assert "review_data_unavailable" not in row["blockers"]
    assert not row["review_ready"]
    assert row["cv"]["document_url"] is None
    assert row["cv"]["evidence_linked_claims"] == []
    import re

    for code in row["cv"]["warnings"] + row["cv"]["blockers"]:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code)


@pytest.mark.parametrize(
    "value",
    [
        "NCC Group",
        "NCC Group plc",
        "NCC Group UK",
        "NCC",
        "nccgroup.com",
        "N.C.C. Group",
        "???????????????????????????",
        "N\u200bCC Group",
        "Example / NCC Group",
        "Confidential client",
        "",
        None,
        "unknown",
        "Example or Other",
        123,
    ],
)
def test_excluded_employer_identifiers(value):
    assert not employer_allowed(value)


def test_scoped_projection_excludes_protected_records(local):  # noqa: F811
    queue, jobs, settings = local
    safe = publish(jobs, job("safe", score=78, posted_at=queue.now, availability="open"))
    blocked = publish(jobs, job("blocked").model_copy(update={"employer": "NCC Group plc"}))
    missing = publish(jobs, job("missing").model_copy(update={"employer": None}))
    ambiguous = publish(jobs, job("ambiguous"))
    eligible, protected, unidentified, conflict = [
        queue.add([vacancy.hiringcafe_id])[0] for vacancy in (safe, blocked, missing, ambiguous)
    ]
    with queue.repo.db as db:
        db.execute(
            "INSERT INTO application_keys VALUES ('requisition', ?, ?)",
            (json.dumps(["ncc-group", "synthetic"]), conflict.id),
        )
        # If a projection reaches an excluded application's payload, deserialisation fails.
        for item in (protected, unidentified, conflict):
            db.execute(
                "UPDATE applications SET record=json_set(record, '$.state', 'invalid_fixture') "
                "WHERE id=?",
                (item.id,),
            )
        db.execute(
            "INSERT INTO history_evidence VALUES (1,'tracker','synthetic','fixture',?,?)",
            (
                queue.now.isoformat(),
                json.dumps({"employer": "NCC Group UK", "invalid_record": True}),
            ),
        )

    data = hq_read.projection(settings, now=queue.now)
    assert {item["id"] for item in data["applications"]} == {eligible.id}
    assert {item["source_id"] for item in data["vacancies"]} == {"safe"}
    assert "NCC" not in json.dumps(data)


def test_freshness_fit_and_worker_progress(local):  # noqa: F811
    queue, jobs, settings = local
    now = queue.now
    for key, posted in (
        ("fresh", now - timedelta(hours=23, minutes=59)),
        ("older", now - timedelta(hours=25)),
        ("unknown", now.date()),
        ("undated", None),
        ("legacy-lease", now - timedelta(hours=1)),
    ):
        jobs.upsert(
            job(key, score=68, posted_at=posted, availability="open", salary_minimum="32500.50"),
            "synthetic",
        )
    queued, active, legacy = [queue.add([key])[0] for key in ("fresh", "older", "legacy-lease")]
    with queue.repo.db as db:
        for item in (queued, active, legacy):
            item.history_status = "clear"
            queue.repo.save(item)
            body = {
                "version": 1,
                "kind": "preparation",
                "application_id": item.id,
                "hiringcafe_id": item.hiringcafe_id,
                "payload": {},
            }
            digest = fingerprint(body)
            request = OrchestrationRequest(
                **body,
                request_id=digest,
                request_fingerprint=digest,
                created_at=now,
            )
            db.execute(
                "INSERT INTO orchestration_requests VALUES (?,?)",
                (digest, request.model_dump_json()),
            )
            if item.id != queued.id:
                lease = {
                    "version": 2 if item.id == active.id else 1,
                    "claim_nonce": "a" * 64 if item.id == active.id else None,
                    "lease_expires_at": (now + timedelta(hours=1)).isoformat(),
                }
                db.execute(
                    "INSERT INTO bridge_dispatches VALUES (?,?,1,?,'published',?)",
                    (f"synthetic-{item.id}", digest, item.id, json.dumps(lease)),
                )

    data = hq_read.projection(settings, now=now)
    data = json.loads(json.dumps(data))
    vacancies = {row["source_id"]: row for row in data["vacancies"]}
    assert vacancies["fresh"]["salary"]["minimum"] == 32500.50
    assert {key: row["posting_bucket"] for key, row in vacancies.items()} == {
        "fresh": "fresh",
        "older": "recent",
        "unknown": "unknown",
        "undated": "unknown",
        "legacy-lease": "fresh",
    }
    assert vacancies["fresh"]["suitability"] == {
        "score": 68,
        "status": "provisional",
        "source": None,
        "reason": "undated",
        "gaps": [],
    }
    apps = {row["id"]: row for row in data["applications"]}
    assert apps[queued.id]["stage"] == "awaiting_preparation"
    assert apps[active.id]["stage"] == "processing"
    assert apps[legacy.id]["preparation"] == "worker_unverified"
    assert apps[legacy.id]["stage"] == "awaiting_preparation"
    assert data["health"]["worker_status"] == "active_request"


@pytest.mark.parametrize(
    "preparation", ["queued", "awaiting_claim", "backoff", "worker_unverified"]
)
@pytest.mark.parametrize("hard_error", [False, True])
def test_pending_cv_does_not_fail_on_later_form_checks(local, monkeypatch, preparation, hard_error):  # noqa: F811
    queue, jobs, settings = local
    publish(jobs, job("pending-cv", score=80, availability="open"), at=queue.now)
    app = queue.add(["pending-cv"])[0]
    app.history_status = "clear"
    queue.repo.save(app)
    view = queue.view(app) | {"employer_availability": {"availability": "open"}}
    blockers = [
        "application_fields_unverified",
        "automatic_submission_compatibility_unverified",
        "materials_quality_not_current",
    ]
    if hard_error:
        blockers.append("review_data_unavailable")
    monkeypatch.setattr(hq_read, "cv_row", lambda *_: None)
    monkeypatch.setattr(
        hq_read,
        "current_review",
        lambda *_: (
            {"snapshot": {"fields": []}, "blockers": blockers, "fingerprint": "fixture"},
            True,
        ),
    )
    row = hq_read.application_row(queue, app, app.id, view, preparation, True, settings)
    assert row["stage"] == ("system_blocked" if hard_error else "awaiting_preparation")
    assert row["workflow_group"] == "preparing"
    assert row["questions"] == []
    assert not row["review_ready"]
    assert "cv_not_prepared" in row["blockers"]
    assert "application_fields_unverified" in row["blockers"]


@pytest.mark.parametrize(
    ("quality", "requirements", "stage"),
    [
        ("failed", [], "system_blocked"),
        ("passed", ["Work authorisation?"], "needs_candidate_input"),
        ("passed", [], "ready_for_review"),
    ],
)
def test_current_quality_and_screening_gate_readiness(
    local,  # noqa: F811
    monkeypatch,
    quality,
    requirements,
    stage,
):
    queue, jobs, settings = local
    publish(jobs, job("review", score=80, availability="open"), at=queue.now)
    app = queue.add(["review"])[0]
    with queue.repo.db:
        app.state = State.MATERIALS_READY
        app.history_status = "clear"
        app.materials_version = 1
        queue.repo.save(app)

    monkeypatch.setattr(
        hq_read,
        "cv_row",
        lambda *_: {
            "version": 1,
            "quality": quality,
            "blockers": [] if quality == "passed" else ["materials_quality_not_current"],
        },
    )
    blockers = (
        ["materials_quality_not_current"]
        if quality == "failed"
        else ["required_field_unresolved:question"]
        if requirements
        else []
    )
    monkeypatch.setattr(hq_read, "current_review", lambda *_: ({"blockers": blockers}, False))
    monkeypatch.setattr(
        hq_read,
        "missing_candidate_fields",
        lambda *_: [{"id": "question", "label": question} for question in requirements],
    )
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert row["stage"] == stage
    assert row["review_ready"] is (stage == "ready_for_review")
    assert row["questions"] == requirements


def test_confirmed_submission_requires_evidence(local):  # noqa: F811
    queue, jobs, settings = local
    for key in ("uncertain", "confirmed"):
        publish(jobs, job(key, score=80, availability="open"), at=queue.now)
    uncertain, confirmed = [queue.add([key])[0] for key in ("uncertain", "confirmed")]
    with queue.repo.db as db:
        for app in (uncertain, confirmed):
            app.state = State.SUBMITTED
            queue.repo.save(app)
        db.execute(
            "INSERT INTO submission_approvals VALUES (1,?,'fixture','{}','test',?,NULL)",
            (confirmed.id, queue.now.isoformat()),
        )
        db.execute(
            "INSERT INTO submission_attempts "
            "VALUES ('fixture',?,1,'confirmed_submitted',?,NULL,NULL)",
            (confirmed.id, queue.now.isoformat()),
        )
    rows = {row["id"]: row for row in hq_read.projection(settings, now=queue.now)["applications"]}
    assert rows[uncertain.id]["stage"] == "submission_uncertain"
    assert rows[confirmed.id]["stage"] == "confirmed_submission"


def test_preview_adapter_does_not_receive_or_dispatch_commands(monkeypatch):
    monkeypatch.setattr(hq_read, "projection", lambda *args, **kwargs: {"version": 2})
    received = []

    def send(*args):
        received.append(args)
        return {"status": "accepted", "commands": [{"action": "prepare"}]}

    monkeypatch.setattr(hq_transport, "send_projection_request", send)
    monkeypatch.setattr(hq, "dispatch", lambda *args: pytest.fail("Unexpected command dispatch"))
    assert hq_read.publish_preview(None, 4173, "synthetic") == "accepted"
    assert received[0][0] == "http://127.0.0.1:4173"
    assert received[0][1] == {"kind": "read_projection", "projection": {"version": 2}}


def test_registered_passing_cv_moves_to_review_while_form_checks_stay_blocked(
    local,  # noqa: F811
    monkeypatch,
):
    queue, jobs, settings = local
    publish(jobs, job("prepared-form-pending", score=80, availability="open"), at=queue.now)
    app = queue.add(["prepared-form-pending"])[0]
    with queue.repo.db:
        app.state = State.MATERIALS_READY
        app.history_status = "clear"
        app.materials_version = 1
        queue.repo.save(app)
    monkeypatch.setattr(
        hq_read,
        "cv_row",
        lambda *_: {"version": 1, "quality": "passed_with_warnings", "blockers": []},
    )
    blockers = ["application_fields_unverified", "automatic_submission_compatibility_unverified"]
    monkeypatch.setattr(hq_read, "current_review", lambda *_: ({"blockers": blockers}, True))
    monkeypatch.setattr(hq_read, "missing_candidate_fields", lambda *_: [])
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert row["workflow_group"] == "review"
    assert row["review_group"] == "Ready for review"
    assert not row["review_ready"]
    assert row["approval"] == "none" and row["submission"] == "none"
    assert set(blockers) <= set(row["blockers"])


def test_worker_assessment_registration_uses_writable_vacancy_store_and_replays(
    local,  # noqa: F811
):
    from sqlite3 import OperationalError

    from test_orchestration import make_response

    from hiringcafe_autoapply.models.orchestration import OrchestrationResponse
    from hiringcafe_autoapply.services.local_hq import writable_queue
    from hiringcafe_autoapply.services.orchestration import (
        import_response,
        issue_request,
        request_status,
        vacancy_payload,
    )

    queue, jobs, settings = local
    publish(
        jobs,
        job(
            "assessment-handoff",
            score=None,
            description="Build and test software.",
            availability="open",
        ),
        at=queue.now,
    )
    app = queue.add(["assessment-handoff"])[0]
    scope = vacancy_payload(queue.view(app)["vacancy"])
    _, request = issue_request(
        queue.repo,
        settings.orchestration_directory,
        app,
        "suitability",
        {
            "vacancy": scope,
            "vacancy_fingerprint": fingerprint(scope),
        },
    )
    response = OrchestrationResponse.model_validate(
        make_response(
            request.model_dump(mode="json"),
            "completed",
            {
                "vacancy_fingerprint": fingerprint(scope),
                "score": 80,
                "skills_gaps": [],
            },
        )
    )
    # The user-command queue remains read-only for vacancy data.
    with writable_queue(settings) as ordinary, pytest.raises(OperationalError, match="readonly"):
        import_response(settings, ordinary, settings.orchestration_directory, response)
    with writable_queue(settings, vacancy_writes=True) as worker:
        assert (
            import_response(settings, worker, settings.orchestration_directory, response)
            == "completed"
        )
        assert (
            import_response(settings, worker, settings.orchestration_directory, response)
            == "replay"
        )
        assert request_status(worker.repo, request.request_id) == "completed"
        assert worker.view(worker.repo.get(app.id))["effective_score"] == 80
        assert worker.vacancies.db.execute(
            "SELECT count(*) FROM published_assessments"
        ).fetchone() == (1,)


def test_known_employer_link_remains_available_without_claiming_verification(local):  # noqa: F811
    from hiringcafe_autoapply.services.orchestration import safe_write

    queue, jobs, settings = local
    publish(jobs, job("known-link", score=80, availability="unknown"), at=queue.now)
    app = queue.add(["known-link"])[0]
    path = settings.orchestration_directory / "destinations" / f"{app.id}.json"
    safe_write(
        path,
        {
            "hiringcafe_id": app.hiringcafe_id,
            "url": "https://careers.example.org/job/123",
            "reference": "https://careers.example.org",
            "source": "employer_careers",
        },
    )
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert row["employer_url"] == "https://careers.example.org/job/123"
    assert not row["review_ready"]
    assert row["submission"] == "none"
    safe_write(
        path,
        {
            "hiringcafe_id": "different-job",
            "url": "https://careers.example.org/job/123",
            "reference": "https://careers.example.org",
            "source": "employer_careers",
        },
    )
    [row] = hq_read.projection(settings, now=queue.now)["applications"]
    assert row["employer_url"] is None


def test_site_location_bounds_only_display_value():
    from hiringcafe_autoapply.services.hq_read import site_location

    assert site_location(None) is None
    assert site_location("London, UK") == "London, UK"
    exact = "a" * 512
    assert site_location(exact) == exact
    original = "London, UK; " + "a" * 600
    display = site_location(original)
    assert display.startswith("London, UK; ")
    assert display.endswith("\u2026")
    assert len(display.encode("utf-16-le")) <= 1024
    assert len(original) > 512
    assert len(site_location("\U0001f600" * 300).encode("utf-16-le")) <= 1024
