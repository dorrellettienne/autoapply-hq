import hashlib
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.cli import main
from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.models.application import (
    PreparationRequest,
    PreparationResponse,
    State,
    fingerprint,
)
from hiringcafe_autoapply.models.candidate import CandidateBundle
from hiringcafe_autoapply.models.handoff import HandoffBundle
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.models.materials import (
    ATSReport,
    ATSStage,
    HostedDraft,
    parse_response,
    seal,
)
from hiringcafe_autoapply.models.native_cv import (
    CopyIdentity,
    CopyPlanInput,
    NativeHostedDraft,
    seal_native,
)
from hiringcafe_autoapply.services.application_catalog import CandidateCatalog, VacancyCatalog
from hiringcafe_autoapply.services.application_history import (
    HEADERS,
    Evidence,
    GmailHistory,
    export_tracker_update,
    import_evidence,
    parse_tracker,
    reconcile_history,
    resolve_history,
)
from hiringcafe_autoapply.services.application_queue import ApplicationQueue
from hiringcafe_autoapply.services.cv_policy import (
    validate_materials_policy,
    verify_public_repository,
)
from hiringcafe_autoapply.services.materials import (
    list_ats,
    render_materials,
    save_ats,
    write_docx,
    write_pdf,
)
from hiringcafe_autoapply.services.native_cv import (
    begin_copy,
    bind_copy,
    native_exports,
    plan_native,
    rebind_recovered_description,
    record_native,
    validate_exports,
    verify_project_links,
)
from hiringcafe_autoapply.services.quality import (
    evaluate_quality,
    quality_status,
    request_refinement,
)
from hiringcafe_autoapply.services.sync import reconcile
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
    QueueError,
)
from hiringcafe_autoapply.storage.candidate_repository import (
    CandidateRepository,
    open_candidate_database,
)
from hiringcafe_autoapply.storage.database import open_database
from hiringcafe_autoapply.storage.job_repository import JobRepository

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)


def job(key, *, score=None, gaps=None, **fields):
    return Job(
        hiringcafe_id=key,
        title="Engineer",
        employer="Synthetic Employer",
        discovery_source="public",
        suitability_score=score,
        skills_gaps=gaps,
        discovered_at=NOW,
        **({"description": "Synthetic vacancy description"} | fields),
    )


def publish(repo, vacancy, at=NOW, run="run", query="software/uk-remote"):
    return repo.upsert(vacancy, query, observed_at=at, assessment_run_id=run)


@pytest.fixture
def workspace(tmp_path):
    vacancy_file = tmp_path / "vacancies.sqlite3"
    candidate_file = tmp_path / "candidate.sqlite3"
    queue_file = tmp_path / "applications.sqlite3"
    with (
        closing(open_database(vacancy_file)) as vacancies,
        closing(open_candidate_database(candidate_file)) as candidates,
        closing(open_database(queue_file, schema=APPLICATION_SCHEMA)) as applications,
    ):
        candidate = CandidateRepository(candidates)
        candidate.import_records(
            CandidateBundle.model_validate(
                {
                    "version": 1,
                    "records": [
                        {
                            "id": "employment",
                            "kind": "employment",
                            "source": {"kind": "candidate"},
                            "verification": "self_reported",
                            "updated_at": NOW,
                            "employer": "Example Company",
                            "title": "Engineer",
                        },
                        {
                            "id": "speculative",
                            "kind": "statement",
                            "source": {"kind": "candidate"},
                            "verification": "inferred",
                            "updated_at": NOW,
                            "text": "Possible exposure",
                        },
                    ],
                }
            ).records
        )
        queue = ApplicationQueue(
            ApplicationRepository(applications),
            VacancyCatalog(vacancies),
            CandidateCatalog(candidate),
            now=NOW,
            max_age=timedelta(days=7),
        )
        yield queue, JobRepository(vacancies), (vacancy_file, candidate_file, queue_file)


def test_v2_ingestion_preserves_zero_provenance_and_publisher_revisions(workspace):
    queue, repo, _ = workspace
    bundle = HandoffBundle.model_validate(
        {
            "platform": "hiringcafe",
            "version": 2,
            "runs": [
                {
                    "run_id": "publisher-1",
                    "run_timestamp": NOW,
                    "coverage": {
                        "vacancy_count": 1,
                        "searches": [],
                        "verification_limitations": [],
                    },
                    "vacancies": [
                        {
                            "discovery_source": "public",
                            "query": "software/uk-remote",
                            "job": {"id": "zero", "suitability_score": 0, "skills_gaps": ["SQL"]},
                        }
                    ],
                }
            ],
        }
    )
    for _ in range(2):
        report = reconcile(repo, "json", lambda _: bundle)
        assert report.invalid_rows == 0
    (app,) = queue.add(["zero"])
    assert app.state == State.QUEUED
    view = queue.view(app)
    assert view["effective_score"] == 0
    assert view["assessment"].skills_gaps == ["SQL"]
    assert len(view["assessment"].observations) == 1
    assert view["assessment"].observations[0]["run_id"] == "publisher-1"
    assert view["assessment"].observations[0]["query"] == "software/uk-remote"
    assert view["assessment"].observations[0]["source"] == "public"


def test_missing_stale_undated_and_conflicting_assessments(workspace):
    queue, repo, _ = workspace
    publish(repo, job("missing"))
    publish(repo, job("gap-only", gaps=[]))
    publish(repo, job("old", score=82), NOW - timedelta(days=8))
    repo.upsert(job("undated", score=80), "old-import")
    publish(repo, job("conflict", score=78), query="first")
    publish(repo, job("conflict", score=80), query="second")
    apps = queue.add(["missing", "gap-only", "old", "undated", "conflict"])
    for app, reason in zip(
        apps, ("missing", "missing", "stale", "undated", "conflicting"), strict=True
    ):
        assert queue.view(app)["assessment"].reason == reason
        assert queue.view(app)["effective_score"] is None
        assert app.state == State.ASSESSMENT_REQUIRED
    with pytest.raises(QueueError, match="current assessment"):
        queue.transition(apps[0].id, State.ASSESSMENT_REQUIRED, State.QUEUED)


def test_new_publisher_run_supersedes_old_score_but_keeps_provenance(workspace):
    queue, repo, _ = workspace
    publish(
        repo, job("refresh", score=40, gaps=["First gap"]), NOW - timedelta(days=1), run="older"
    )
    (app,) = queue.add(["refresh"])
    publish(repo, job("refresh", score=65, gaps=[]), NOW, run="newer")
    view = queue.view(app)
    assert view["effective_score"] == 65
    assert view["assessment"].skills_gaps == []
    assert [(a["run_id"], a["score"]) for a in view["assessment"].observations] == [
        ("newer", 65),
        ("older", 40),
    ]
    assert queue.repo.get(app.id).manual_score is None


def test_review_cannot_approve_unresolved_materials(workspace):
    queue, repo, _ = workspace
    publish(repo, job("needs-answer", score=70, availability="open"))
    (app,) = queue.add(["needs-answer"])
    queue.reconcile(app.id, "clear", "Local tracker reviewed")
    request = queue.preparation_request(
        app.id,
        [],
        ["cv", "application_answers"],
        [{"id": "q", "prompt": "Required answer"}],
    )
    queue.transition(app.id, State.QUEUED, State.PREPARING)
    queue.register_materials(
        app.id,
        0,
        PreparationResponse(
            source_request_id=request.request_id,
            cv_content="Example CV",
            unknown_question_ids=["q"],
        ),
    )
    queue.transition(app.id, State.PREPARING, State.MATERIALS_READY)
    queue.transition(app.id, State.MATERIALS_READY, State.REVIEW)
    with pytest.raises(QueueError, match="Resolve missing materials"):
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1)
    assert queue.repo.get(app.id).approved_version is None


def test_priority_availability_salary_and_manual_override(workspace):
    queue, repo, _ = workspace
    common = {"availability": "open", "currency": "GBP", "salary_frequency": "yearly"}
    publish(repo, job("good", score=80, salary_minimum=31_000, **common))
    publish(repo, job("low", score=80, salary_minimum=25_000, **common))
    publish(repo, job("closed", score=100, availability="closed"))
    publish(repo, job("previous", score=90, **common))
    good, low, closed, previous = queue.add(["good", "low", "closed", "previous"])
    queue.reconcile(previous.id, "previously_submitted", "Local tracker row")
    assert [r["application"].id for r in queue.queue()][:2] == [good.id, low.id]
    queue.manual_override(low.id, "manual_priority", 5, "Candidate prioritised this role")
    queue.manual_override(closed.id, "manual_priority", 100, "Closed role test")
    assert queue.queue()[0]["application"].id == low.id
    queue.manual_override(low.id, "manual_score", 0, "Manual decision")
    publish(repo, job("low", score=91, **common), NOW - timedelta(hours=1), run="earlier")
    view = queue.view(queue.repo.get(low.id))
    assert view["effective_score"] == 0 and view["effective_assessment_source"] == "manual"
    assert view["assessment"].score == 80
    queue.manual_override(low.id, "manual_score", None, "Restore publisher assessment")
    assert queue.view(queue.repo.get(low.id))["effective_score"] == 80


@pytest.mark.parametrize("merge_key", ["requisition", "application"])
def test_duplicate_identity_prevents_second_application(workspace, merge_key):
    queue, repo, _ = workspace
    identity = (
        {"requisition_verified": True, "employer_requisition_id": "R-1"}
        if merge_key == "requisition"
        else {"canonical_application_url": "https://example.invalid/apply/one#section"}
    )
    publish(repo, job("one", **identity))
    (first,) = queue.add(["one"])
    publish(repo, job("alias", **identity))
    assert queue.add(["one", "alias"]) == [first]
    assert len(queue.repo.list_applications()) == 1
    assert len(queue.repo.history(first.id)) == 1


def test_later_identity_collision_preserves_both_histories_and_blocks_writes(workspace):
    queue, repo, _ = workspace
    url = "https://example.invalid/apply/bridge"
    publish(repo, job("old-a", canonical_application_url=url))
    publish(repo, job("old-b"))
    first, second = queue.add(["old-a", "old-b"])
    publish(repo, job("old-b", canonical_application_url=url))
    with pytest.raises(QueueError, match="Multiple applications"):
        queue.add(["old-b"])
    assert "identity_collision" in queue.view(first)["issues"]
    assert "identity_collision" in queue.view(second)["issues"]
    assert len(queue.repo.history(first.id)) == len(queue.repo.history(second.id)) == 1


def test_lifecycle_approval_version_retry_and_submission_reconciliation(workspace):
    queue, repo, _ = workspace
    publish(repo, job("ready", score=90, availability="open"))
    (app,) = queue.add(["ready"])
    with pytest.raises(QueueError, match="not allowed"):
        queue.transition(app.id, State.QUEUED, State.APPROVED)
    request = queue.preparation_request(app.id, ["employment"], ["cv"], [])
    assert queue.preparation_request(app.id, ["employment"], ["cv"], []) == request
    assert (
        sum(e["action"] == "preparation_request_exported" for e in queue.repo.history(app.id)) == 1
    )
    response = PreparationResponse(
        source_request_id=request.request_id, cv_content="Reviewed draft"
    )
    queue.transition(app.id, State.QUEUED, State.PREPARING)
    queue.register_materials(app.id, 0, response)
    queue.register_materials(app.id, 0, response)
    queue.transition(app.id, State.PREPARING, State.MATERIALS_READY)
    queue.transition(app.id, State.MATERIALS_READY, State.REVIEW)
    with pytest.raises(QueueError, match="clear history"):
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1)
    queue.reconcile(app.id, "clear", "Tracker reviewed")
    approved = queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1)
    assert approved.approved_version == approved.materials_version == 1
    assert approved.approved_fingerprint == approved.materials_fingerprint
    assert queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1) == approved
    changed = queue.register_materials(
        app.id, 1, response.model_copy(update={"cv_content": "New draft"})
    )
    assert changed.state == State.MATERIALS_READY and changed.approved_version is None
    assert changed.materials_version == 2
    assert any(e.get("approval_invalidated") for e in queue.repo.history(app.id))
    with pytest.raises(QueueError, match="version changed"):
        queue.register_materials(app.id, 0, response)
    queue.transition(app.id, State.MATERIALS_READY, State.REVIEW)
    with pytest.raises(QueueError, match="current materials version"):
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1)
    queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=2)
    with pytest.raises(QueueError, match="external submission event"):
        queue.transition(app.id, State.APPROVED, State.SUBMITTING)
    queue.transition(app.id, State.APPROVED, State.SUBMITTING, reference="Synthetic external log")
    queue.transition(
        app.id, State.SUBMITTING, State.UNVERIFIED, reference="Synthetic unclear outcome"
    )
    with pytest.raises(QueueError, match="Resolve the existing submission"):
        queue.reconcile(app.id, "clear", "Premature clearance")
    submitted = queue.transition(
        app.id, State.UNVERIFIED, State.SUBMITTED, reference="Synthetic receipt"
    )
    assert submitted.history_status == "previously_submitted"
    assert (
        len([e for e in queue.repo.history(app.id) if e["action"] == "materials_registered"]) == 2
    )


def test_preparation_contract_evidence_binding_and_unknown_answers(workspace):
    queue, repo, _ = workspace
    publish(repo, job("evidence", score=70))
    (app,) = queue.add(["evidence"])
    with pytest.raises(QueueError, match="Inferred"):
        queue.preparation_request(app.id, ["speculative"], ["cv"], [])
    request = queue.preparation_request(
        app.id, ["employment"], ["cv", "application_answers"], [{"id": "q1", "prompt": "Example?"}]
    )
    assert request.candidate_fingerprint == app.candidate_fingerprint
    assert request.evidence[0].record["id"] == "employment"
    assert request.evidence[0].verification == "self_reported"
    with pytest.raises(ValidationError, match="fingerprint"):
        PreparationRequest.model_validate(
            request.model_dump() | {"requested_materials": ["cover_letter"]}
        )
    response = PreparationResponse(
        source_request_id=request.request_id, unknown_question_ids=["q1"]
    )
    response.validate_against(request)
    with pytest.raises(ValueError, match="outside"):
        response.model_copy(update={"evidence_ids": ["bad"]}).validate_against(request)
    with pytest.raises(ValueError, match="omits required"):
        response.model_copy(update={"unknown_question_ids": []}).validate_against(request)


def test_cli_add_and_replay_keep_source_databases_byte_identical(workspace, monkeypatch, capsys):
    _, repo, (vacancies, candidates, application) = workspace
    publish(repo, job("genuine-shaped"))
    for env, value in (
        ("HIRINGCAFE_DATABASE_PATH", vacancies),
        ("HIRINGCAFE_CANDIDATE_DATABASE_PATH", candidates),
        ("HIRINGCAFE_APPLICATION_DATABASE_PATH", application),
    ):
        monkeypatch.setenv(env, str(value))
    expected = (vacancies.read_bytes(), candidates.read_bytes())
    for _ in range(2):
        assert main(["application-add", "--all"]) == 0
        assert len(json.loads(capsys.readouterr().out)) == 1
    assert main(["application-assessment-required"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["score"] is None and "submission_history_unknown" in rows[0]["issues"]
    assert main(["application-history", str(rows[0]["id"])]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert (vacancies.read_bytes(), candidates.read_bytes()) == expected


def test_hosted_materials_reject_tampering_and_unlinked_claims(workspace):
    queue, repo, _ = workspace
    publish(repo, job("materials", description="Full synthetic vacancy description"))
    (app,) = queue.add(["materials"])
    req = queue.preparation_request(app.id, ["employment"], ["cv"], [])
    draft = HostedDraft.model_validate(
        {
            "source_request_id": req.request_id,
            "cv_content": "Engineer",
            "claim_evidence": [{"text": "Engineer", "evidence_ids": ["employment"]}],
        }
    )
    response = seal(draft)
    with pytest.raises(ValidationError, match="fingerprint"):
        parse_response(response.model_dump() | {"cv_content": "Senior Engineer"})
    with pytest.raises(ValidationError, match="response_fingerprint"):
        parse_response(draft.model_dump())
    invalid = HostedDraft.model_validate(
        draft.model_dump()
        | {
            "claim_evidence": [{"text": "Engineer", "evidence_ids": ["other"]}],
        }
    )
    with pytest.raises(QueueError, match="outside"):
        queue.register_materials(app.id, 0, seal(invalid))
    invalid = HostedDraft.model_validate(
        draft.model_dump()
        | {
            "claim_evidence": [{"text": "Senior Engineer", "evidence_ids": ["employment"]}],
        }
    )
    with pytest.raises(QueueError, match="distinct line"):
        queue.register_materials(app.id, 0, seal(invalid))
    registered = queue.register_materials(app.id, 0, response)
    assert queue.register_materials(app.id, 0, response) == registered
    assert registered.materials_version == 1


def test_ats_storage_is_version_bound_and_idempotent(workspace):
    queue, repo, _ = workspace
    vacancy = job("audit", description="Complete job description")
    publish(repo, vacancy)
    (app,) = queue.add(["audit"])
    req = queue.preparation_request(app.id, [], ["cv"], [])
    response = PreparationResponse(source_request_id=req.request_id, cv_content="Example CV")
    current = queue.register_materials(app.id, 0, response)
    stage = {
        "assessed_text_fingerprint": fingerprint("Mask"),
        "source_text_fingerprint": fingerprint(response.cv_content),
        "structure_score": 80,
        "keyword_match_rate": 25,
        "matched_keywords": ["Python"],
        "missing_keywords": ["SQL"],
        "recommendations": ["Use standard headings"],
    }
    report = ATSReport.model_validate(
        {
            "provider": "ats_resume_checker",
            "source_request_id": req.request_id,
            "job_description_fingerprint": fingerprint(vacancy.description),
            "materials_fingerprint": current.materials_fingerprint,
            "initial": stage,
            "final": stage,
            "bullet_review": {
                "average_score": 60,
                "common_issues": [],
                "formula": "Action and result",
            },
        }
    )
    assert save_ats(queue.repo, app.id, 1, report)["inserted"]
    assert not save_ats(queue.repo, app.id, 1, report)["inserted"]
    assert list_ats(queue.repo, app.id, 1)[0]["report"] == report
    newer = response.model_copy(update={"cv_content": "Revised CV"})
    queue.register_materials(app.id, 1, newer)
    with pytest.raises(QueueError, match="does not match"):
        save_ats(queue.repo, app.id, 2, report)
    assert list_ats(queue.repo, app.id, 2) == []
    assert len(list_ats(queue.repo, app.id, 1)) == 1


def test_render_editable_and_text_materials_with_questions(workspace, monkeypatch, tmp_path):
    docx = pytest.importorskip("docx")
    pytest.importorskip("reportlab")
    monkeypatch.chdir(tmp_path)
    queue, repo, _ = workspace
    publish(repo, job("render"))
    (app,) = queue.add(["render"])
    request = queue.preparation_request(
        app.id,
        ["employment"],
        ["cv", "cover_letter", "application_answers"],
        [{"id": "q", "prompt": "Example question"}],
    )
    response = PreparationResponse.model_validate(
        {
            "source_request_id": request.request_id,
            "cv_content": "Example Candidate\n\nExperience\n- Engineer",
            "cover_letter": "Dear hiring team,\n\nI am applying for the role.",
            "answers": [{"question_id": "q", "text": "Engineer", "evidence_ids": ["employment"]}],
        }
    )
    queue.register_materials(app.id, 0, response)
    result = render_materials(queue.repo, app.id, 1)
    paths = {Path(path).name: Path(path) for path in result["files"]}
    assert len(paths) == 7
    editable = docx.Document(paths["cv.docx"])
    assert not editable.tables and not editable.inline_shapes
    assert [p.text for p in editable.paragraphs] == [
        "Example Candidate",
        "Experience",
        "- Engineer",
    ]
    assert paths["cv.txt"].read_text(encoding="utf-8").strip() == response.cv_content
    assert paths["cv.pdf"].read_bytes().startswith(b"%PDF")
    assert (
        json.loads(paths["application-answers.json"].read_text())["answers"][0]["text"]
        == "Engineer"
    )
    assert render_materials(queue.repo, app.id, 1) == result


def native_setup(workspace):
    queue, repo, (_, candidate_file, _) = workspace
    with closing(open_candidate_database(candidate_file)) as db:
        candidates = CandidateRepository(db)
        candidates.import_records(
            CandidateBundle.model_validate(
                {
                    "version": 1,
                    "records": [
                        {
                            "id": "profile",
                            "kind": "profile",
                            "full_name": "Example Candidate",
                            "email": "candidate@example.invalid",
                            "phone": "00000000000",
                            "verification": "self_reported",
                            "source": {"kind": "candidate"},
                            "updated_at": NOW,
                        }
                    ],
                }
            ).records
        )
        queue.candidates = CandidateCatalog(candidates)
    publish(repo, job("native", score=90, availability="open", description="Complete description"))
    (app,) = queue.add(["native"])
    request = queue.preparation_request(app.id, ["profile"], ["cv"], [])
    plan = CopyPlanInput(
        source_request_id=request.request_id,
        master_document_id="protected-master",
        master_revision="revision-one",
        source_fingerprint=fingerprint("master"),
        folder_id="private-folder",
    )
    return queue, app, request, plan


def synthetic_copy(reservation, identifier="private-copy"):
    return CopyIdentity(
        document_id=identifier,
        document_url=f"https://docs.google.com/document/d/{identifier}/edit",
        title=reservation["title"],
        folder_id=reservation["folder_id"],
        mime_type="application/vnd.google-apps.document",
        private=True,
    )


def test_protected_master_and_single_copy_attempt(workspace):
    queue, app, request, plan = native_setup(workspace)
    assert "Independent computer science study" in request.hosted_instructions
    assert "GitHub Project Link: Link" in request.hosted_instructions
    with pytest.raises(ValidationError, match="fingerprint"):
        PreparationRequest.model_validate(
            request.model_dump() | {"hosted_instructions": "different text"}
        )
    with pytest.raises(QueueError, match="protected master"):
        plan_native(queue.repo, app.id, 0, "wrong-id", plan)
    reservation = plan_native(queue.repo, app.id, 0, "protected-master", plan)
    copy = synthetic_copy(reservation)
    assert reservation["title"] == "Example Candidate CV - Synthetic Employer - Engineer"
    with pytest.raises(QueueError, match="reservation"):
        bind_copy(queue.repo, app.id, 1, copy)
    assert begin_copy(queue.repo, app.id, 1)["copy_permitted"]
    assert not begin_copy(queue.repo, app.id, 1)["copy_permitted"]
    with pytest.raises(QueueError, match="reservation"):
        bind_copy(queue.repo, app.id, 1, synthetic_copy(reservation, "protected-master"))
    bound = bind_copy(queue.repo, app.id, 1, copy)
    assert bind_copy(queue.repo, app.id, 1, copy) == bound
    assert plan_native(queue.repo, app.id, 0, "protected-master", plan) == bound
    with pytest.raises(QueueError, match="already has"):
        bind_copy(queue.repo, app.id, 1, synthetic_copy(reservation, "second-copy"))
    assert queue.repo.db.execute("SELECT COUNT(*) FROM application_native_cvs").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("cv_content", "Coursework through 6 Month Lock In"),
        ("cover_letter", "I completed Week 2, Session 3"),
        ("answers", "Built a prototype in W01-D04"),
        ("cv_content", "Evidence: private-curriculum-abc"),
        ("cv_content", "View https://github.com/example/project"),
    ],
)
def test_employer_policy_blocks_internal_metadata_and_raw_repository_urls(workspace, field, text):
    queue, app, request, _ = native_setup(workspace)
    session = request.evidence[0].model_copy(
        update={
            "id": "private-curriculum-abc",
            "record": {"kind": "learning_session", "programme_id": "private-programme"},
        }
    )
    scoped = request.model_copy(update={"evidence": [session]})
    fields = {field: [{"question_id": "q", "text": text}] if field == "answers" else text}
    response = PreparationResponse(source_request_id=request.request_id, **fields)
    with pytest.raises(QueueError, match="Employer materials|repository URLs"):
        validate_materials_policy(response, scoped)
    if field == "cv_content" and "private-curriculum" not in text:
        with pytest.raises(QueueError, match="Employer materials|repository URLs"):
            queue.register_materials(app.id, 0, response)
        assert queue.repo.get(app.id).materials_version is None


def test_learning_evidence_supports_specific_work_without_implying_proficiency(workspace):
    _, _, request, _ = native_setup(workspace)
    evidence = request.evidence[0].model_copy(
        update={"record": {"kind": "skill_evidence", "context": "academic_learning"}}
    )
    request = request.model_copy(update={"evidence": [evidence]})
    facts = "Independent computer science study includes writing Python tests."
    inflated = "Developed advanced Python proficiency."
    for line in (facts, inflated):
        response = HostedDraft(
            source_request_id=request.request_id,
            cv_content=line,
            claim_evidence=[{"text": line, "evidence_ids": [evidence.id]}],
        )
        if line == facts:
            assert validate_materials_policy(response, request) == {}
        else:
            with pytest.raises(QueueError, match="cannot establish proficiency"):
                validate_materials_policy(response, request)


def test_project_hyperlink_must_match_in_google_docs_docx_and_pdf(monkeypatch):
    docx = pytest.importorskip("docx")
    pytest.importorskip("pypdf")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    heading = "Example project | GitHub Project Link: "
    url = "https://github.com/example/repo"
    wrong = "https://github.com/example/other"

    def google_document(label="Link", target=url):
        content = [
            {"textRun": {"content": heading}},
            {"textRun": {"content": label, "textStyle": {"link": {"url": target}}}},
        ]
        return {
            "documentId": "copy",
            "tabs": [
                {"documentTab": {"body": {"content": [{"paragraph": {"elements": content}}]}}}
            ],
        }

    def word_bytes(target):
        document = docx.Document()
        paragraph = document.add_paragraph(heading)
        link = OxmlElement("w:hyperlink")
        relation = paragraph.part.relate_to(target, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
        link.set(qn("r:id"), relation)
        run = OxmlElement("w:r")
        text = OxmlElement("w:t")
        text.text = "Link"
        run.append(text)
        link.append(run)
        paragraph._p.append(link)
        result = BytesIO()
        document.save(result)
        return result.getvalue()

    def pdf_bytes(target, *, wrong_position=False):
        result = BytesIO()
        page = canvas.Canvas(result)
        page.drawString(30, 600, heading)
        x = 30 + page.stringWidth(heading)
        page.drawString(x, 600, "Link")
        if wrong_position:
            page.drawString(30, 500, "Certification Link")
        px, py = (30, 500) if wrong_position else (x, 600)
        page.linkURL(target, (px, py - 2, px + 26, py + 12))
        page.save()
        return result.getvalue()

    response = SimpleNamespace(
        native_document=SimpleNamespace(copy_identity=SimpleNamespace(document_id="copy")),
        cv_content=heading + "Link",
    )
    projects = {"Example project": {url}}
    checked = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.native_cv.verify_public_repository", checked.append
    )
    payloads = {"cv.docx": word_bytes(url), "cv.pdf": pdf_bytes(url)}
    assert verify_project_links(response, payloads, google_document(), projects) == 1
    assert checked == [url]
    with pytest.raises(QueueError, match="missing its repository hyperlink"):
        verify_project_links(response, payloads, google_document(target=None), projects)
    with pytest.raises(QueueError, match="differs from candidate evidence"):
        verify_project_links(
            response, payloads | {"cv.docx": word_bytes(wrong)}, google_document(), projects
        )
    with pytest.raises(QueueError, match="PDF project hyperlinks differ"):
        verify_project_links(
            response, payloads | {"cv.pdf": pdf_bytes(wrong)}, google_document(), projects
        )
    with pytest.raises(QueueError, match="cover the visible Link"):
        verify_project_links(
            response,
            payloads | {"cv.pdf": pdf_bytes(url, wrong_position=True)},
            google_document(),
            projects,
        )


@pytest.mark.parametrize("visibility", ["public", "private", "missing"])
def test_repository_visibility_checked_without_github_credentials(monkeypatch, visibility):
    def github(request, timeout):
        assert request.full_url == "https://api.github.com/repos/example/repo"
        assert timeout > 0 and not request.has_header("Authorization")
        if visibility == "missing":
            raise HTTPError(request.full_url, 404, "Unavailable", None, None)
        record = {
            "private": visibility == "private",
            "visibility": visibility,
            "full_name": "example/repo",
        }
        return BytesIO(json.dumps(record).encode())

    monkeypatch.setattr("hiringcafe_autoapply.services.cv_policy.urlopen", github)
    url = "https://github.com/example/repo"
    if visibility == "public":
        verify_public_repository(url)
    else:
        with pytest.raises(QueueError, match="publicly accessible"):
            verify_public_repository(url)


def test_native_exports_require_matching_bytes_and_order(workspace, tmp_path):
    pytest.importorskip("docx")
    pytest.importorskip("reportlab")
    pytest.importorskip("pypdf")
    queue, app, req, plan = native_setup(workspace)
    reservation = plan_native(queue.repo, app.id, 0, "protected-master", plan)
    cv = "Example Candidate\nSummary\n- Python engineer"
    write_docx(tmp_path / "cv.docx", cv, cv=True)
    write_pdf(tmp_path / "cv.pdf", "Example Candidate\nSummary\n- engineer Python", cv=True)
    (tmp_path / "cv.txt").write_text(cv, encoding="utf-8")
    source = plan.model_dump(exclude={"folder_id", "source_request_id"})
    draft_data = {
        "source_request_id": req.request_id,
        "cv_content": cv,
        "claim_evidence": [{"text": "Example Candidate", "evidence_ids": ["profile"]}],
        "native_document": {
            **source,
            "copy_identity": synthetic_copy(reservation).model_dump(),
            "edited_revision": "copy-revision",
            "final_ats_fingerprint": fingerprint("ats"),
            "export_fingerprints": {
                ext: hashlib.sha256((tmp_path / f"cv.{ext}").read_bytes()).hexdigest()
                for ext in ("docx", "pdf", "txt")
            },
        },
    }
    sealed = seal_native(NativeHostedDraft.model_validate(draft_data))
    with pytest.raises(QueueError, match="same selectable"):
        validate_exports(sealed, tmp_path)
    write_pdf(tmp_path / "cv.pdf", cv, cv=True)
    with pytest.raises(QueueError, match="fingerprints"):
        validate_exports(sealed, tmp_path)
    with pytest.raises(ValidationError, match="master document"):
        NativeHostedDraft.model_validate(
            draft_data
            | {
                "native_document": draft_data["native_document"]
                | {
                    "copy_identity": synthetic_copy(reservation, "protected-master").model_dump(),
                },
            }
        )


def test_native_versions_preserve_history_and_revoke_approval(workspace, tmp_path, monkeypatch):
    pytest.importorskip("docx")
    pytest.importorskip("reportlab")
    pytest.importorskip("pypdf")
    monkeypatch.chdir(tmp_path)
    queue, app, request, plan = native_setup(workspace)
    legacy = PreparationResponse(source_request_id=request.request_id, cv_content="Prior CV")
    queue.transition(app.id, State.QUEUED, State.PREPARING)
    queue.register_materials(app.id, 0, legacy)
    queue.transition(app.id, State.PREPARING, State.MATERIALS_READY)
    queue.transition(app.id, State.MATERIALS_READY, State.REVIEW)
    queue.reconcile(app.id, "clear", "Synthetic tracker reviewed")
    prior = queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=1)
    reservation = plan_native(queue.repo, app.id, 1, "protected-master", plan)
    begin_copy(queue.repo, app.id, 2)
    copy = synthetic_copy(reservation)
    bind_copy(queue.repo, app.id, 2, copy)
    cv = "Example Candidate\ncandidate@example.invalid\n+44 7700 900123\nSummary\n- Python engineer"
    write_docx(tmp_path / "cv.docx", cv, cv=True)
    write_pdf(tmp_path / "cv.pdf", cv, cv=True)
    (tmp_path / "cv.txt").write_text(cv, encoding="utf-8")
    stage = ATSStage(
        assessed_text_fingerprint=fingerprint(cv),
        source_text_fingerprint=fingerprint(cv),
        structure_score=78,
        keyword_match_rate=1,
        matched_keywords=["Python"],
        missing_keywords=[],
        recommendations=[],
    )
    draft = NativeHostedDraft.model_validate(
        {
            "source_request_id": request.request_id,
            "cv_content": cv,
            "claim_evidence": [{"text": "Example Candidate", "evidence_ids": ["profile"]}],
            "native_document": {
                **plan.model_dump(exclude={"folder_id", "source_request_id"}),
                "copy_identity": copy.model_dump(),
                "edited_revision": "copy-revision",
                "final_ats_fingerprint": fingerprint(stage.model_dump(mode="json")),
                "export_fingerprints": {
                    ext: hashlib.sha256((tmp_path / f"cv.{ext}").read_bytes()).hexdigest()
                    for ext in ("docx", "pdf", "txt")
                },
            },
        }
    )
    response = seal_native(draft)
    exports = validate_exports(response, tmp_path)

    def persist(updated):
        record_native(queue.repo, updated, response, exports)

    current = queue.register_materials(app.id, 1, response, persist_native=persist)
    assert prior.approved_version == 1 and current.approved_version is None
    assert current.materials_version == 2 and current.state == State.MATERIALS_READY
    assert queue.register_materials(app.id, 1, response, persist_native=persist) == current
    assert queue.repo.db.execute("SELECT COUNT(*) FROM application_materials").fetchone()[0] == 2
    assert len(native_exports(queue.repo, app.id, 2, response)["files"]) == 3
    queue.transition(app.id, State.MATERIALS_READY, State.REVIEW)
    with pytest.raises(QueueError, match="native CV ATS"):
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=2)
    document = {
        "documentId": copy.document_id,
        "tabs": [
            {
                "documentTab": {
                    "body": {
                        "content": [
                            {"paragraph": {"elements": [{"textRun": {"content": line}}]}}
                            for line in cv.splitlines()
                        ]
                    }
                }
            }
        ],
    }
    monkeypatch.setattr("hiringcafe_autoapply.services.quality.read_document", lambda *_: document)
    settings = Settings(google_cv_document_id="protected-master")
    unavailable = evaluate_quality(
        queue, settings, app.id, 2, evidence_reviewed=True, plugin_unavailable=True
    )
    assert unavailable["outcome"] == "plugin_unavailable"
    report = ATSReport.model_validate(
        {
            "provider": "ats_resume_checker",
            "source_request_id": request.request_id,
            "job_description_fingerprint": fingerprint(request.vacancy.description),
            "materials_fingerprint": current.materials_fingerprint,
            "initial": stage,
            "final": stage,
            "bullet_review": {
                "average_score": 60,
                "common_issues": [],
                "formula": "Action and result",
            },
        }
    )
    with pytest.raises(QueueError, match="does not match"):
        save_ats(
            queue.repo,
            app.id,
            2,
            report.model_copy(
                update={
                    "final": stage.model_copy(update={"structure_score": 90}),
                }
            ),
        )
    with pytest.raises(QueueError, match="does not match"):
        save_ats(queue.repo, app.id, 1, report)
    assert save_ats(queue.repo, app.id, 2, report)["inserted"]
    assert not save_ats(queue.repo, app.id, 2, report)["inserted"]
    assert quality_status(queue, queue.repo.get(app.id))["outcome"] == "assessment_stale"
    with pytest.raises(QueueError, match="passing materials quality assessment"):
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=2)
    result = evaluate_quality(queue, settings, app.id, 2, evidence_reviewed=True)
    assert result["outcome"] == "passed_with_warnings"
    assert result["warnings"] == ["structure_below_advisory_target"]
    assert result["ats_time_source"] == "import_receipt"
    assert result == evaluate_quality(queue, settings, app.id, 2, evidence_reviewed=True)
    assert queue.repo.db.execute("SELECT COUNT(*) FROM application_quality").fetchone()[0] == 2
    with pytest.raises(QueueError, match="refinement limit"):
        request_refinement(queue, app.id, 0)
    assert request_refinement(queue, app.id, 2) == request_refinement(queue, app.id, 2)
    assert (
        queue.transition(app.id, State.REVIEW, State.APPROVED, materials_version=2).approved_version
        == 2
    )
    stored = Path(native_exports(queue.repo, app.id, 2, response)["files"][0])
    stored.write_bytes(b"altered export")
    assert quality_status(queue, queue.repo.get(app.id))["outcome"] == "assessment_stale"
    failed = evaluate_quality(queue, settings, app.id, 2, evidence_reviewed=True)
    assert failed["outcome"] == "failed"
    assert "native_copy_or_export_integrity_unverified" in failed["blockers"]
    assert queue.repo.get(app.id).approved_version is None


def test_quality_reports_missing_answers_and_claims_without_exposing_values(workspace):
    queue, repo, _ = workspace
    publish(repo, job("quality-input", score=90, availability="open", description="Full vacancy"))
    (app,) = queue.add(["quality-input"])
    request = queue.preparation_request(
        app.id,
        ["employment"],
        ["cover_letter", "application_answers"],
        [{"id": "required", "prompt": "Required employer question"}],
    )
    line = "I have relevant employment experience."
    response = seal(
        HostedDraft(
            source_request_id=request.request_id,
            cover_letter=line,
            unknown_question_ids=["required"],
            unsupported_claim_warnings=["A factual claim needs evidence"],
            claim_evidence=[{"text": line, "evidence_ids": ["employment"]}],
        )
    )
    queue.register_materials(app.id, 0, response)
    quality = evaluate_quality(queue, Settings(), app.id, 1, evidence_reviewed=True)
    assert quality["outcome"] == "needs_candidate_input"
    assert set(quality["blockers"]) == {"missing_required_answers", "unresolved_unsupported_claims"}
    assert "A factual claim needs evidence" not in str(quality)


def test_tracker_parser_revisions_and_privacy(workspace):
    queue, _, _ = workspace
    row = [
        "Synthetic Employer",
        "Engineer",
        "REQ-2",
        "https://careers.example.org/jobs/42?utm_source=tracker&auth=private",
        "London",
        "",
        "Private fit notes",
        "",
        "Submitted",
        "22/11/2026",
        "21/11/2026",
        "Employer website",
        "Private message body",
    ]
    with pytest.raises(QueueError, match="headers"):
        parse_tracker([["Company", *HEADERS[1:]]])
    records, skipped = parse_tracker([list(HEADERS), [], row, ["Partial"]])
    (record,) = records
    assert skipped == 1 and record.locator == "Applications!A3:M3"
    assert str(record.application_url) == "https://careers.example.org/jobs/42"
    assert str(record.submitted_on) == "2026-11-21"
    assert "Private" not in record.model_dump_json()
    source = "sheet:test:Applications"
    assert import_evidence(queue.repo, source, records)["inserted"] == 1
    assert import_evidence(queue.repo, source, records)["unchanged"] == 1
    changed = record.model_copy(update={"status": "rejected"})
    assert import_evidence(queue.repo, source, [changed])["revised"] == 1
    assert queue.repo.db.execute("SELECT COUNT(*) FROM history_evidence").fetchone()[0] == 2


def test_history_matches_gate_and_manual_resolution(workspace):
    queue, repo, _ = workspace
    publish(
        repo,
        job(
            "history",
            score=85,
            availability="open",
            employer_requisition_id="REQ-2",
            requisition_verified=True,
            application_url="https://careers.example.org/jobs/42",
            location="London",
        ),
    )
    (app,) = queue.add(["history"])
    assert reconcile_history(queue, app.id)["outcome"] == "history_unavailable"
    row = Evidence(
        locator="test-row",
        employer="Synthetic Employer",
        role="Engineer",
        status="submitted",
        requisition_id="REQ-1",
        location="London",
    )
    import_evidence(queue.repo, "sheet:old", [row])
    assert reconcile_history(queue, app.id)["outcome"] == "no_matching_record"
    possible = row.model_copy(update={"requisition_id": None})
    import_evidence(queue.repo, "sheet:old", [possible])
    result = reconcile_history(queue, app.id, persist=True)
    assert result["outcome"] == "probable_previous_application"
    assert result["evidence"][0]["rationale"] == "employer_and_title"
    assert result == reconcile_history(queue, app.id, persist=True)
    assert queue.repo.db.execute("SELECT COUNT(*) FROM history_reconciliations").fetchone()[0] == 1
    assert "history_duplicate_review" in queue.view(queue.repo.get(app.id))["issues"]
    with pytest.raises(QueueError, match="blocks advancement"):
        queue.transition(app.id, State.QUEUED, State.PREPARING)
    resolved = resolve_history(queue, app.id, "Candidate confirmed this is a different role")
    assert resolved["manual_resolution"]
    assert queue.repo.get(app.id).history_status == "unknown"
    assert "history_duplicate_review" not in queue.view(queue.repo.get(app.id))["issues"]
    exact = row.model_copy(update={"requisition_id": "REQ-2", "requisition_verified": True})
    import_evidence(queue.repo, "sheet:old", [exact])
    result = reconcile_history(queue, app.id, persist=True)
    assert result["outcome"] == "confirmed_previous_application"
    assert not result["manual_resolution"]
    with pytest.raises(QueueError, match="Only ambiguous"):
        resolve_history(queue, app.id, "Cannot override a confirmed duplicate")
    negative = Evidence(
        locator="row-7",
        employer="Synthetic Employer",
        role="Engineer",
        status="not_submitted",
        application_url="https://careers.example.org/jobs/42",
    )
    import_evidence(queue.repo, "sheet:new", [negative])
    assert reconcile_history(queue, app.id)["outcome"] == "conflicting_records"
    after = queue.repo.get(app.id)
    assert after == app


def test_gmail_history_schema_excludes_body_and_supports_employer_response(workspace):
    queue, repo, _ = workspace
    publish(repo, job("gmail-confirmed", score=85, availability="open"))
    (app,) = queue.add(["gmail-confirmed"])
    event = {
        "locator": "abcdef1234567890",
        "employer": "Synthetic Employer",
        "role": "Engineer",
        "status": "interview",
        "hiringcafe_id": app.hiringcafe_id,
        "message_at": NOW.isoformat(),
    }
    base = {"version": 1, "source": "gmail", "coverage": "targeted"}
    with pytest.raises(ValidationError):
        GmailHistory.model_validate(base | {"records": [event | {"body": "Private email body"}]})
    bundle = GmailHistory.model_validate(base | {"records": [event]})
    assert import_evidence(queue.repo, "gmail", bundle.records)["inserted"] == 1
    result = reconcile_history(queue, app.id, persist=True)
    assert result["outcome"] == "confirmed_previous_application"
    assert result["evidence"][0]["locator"] == event["locator"]
    first = export_tracker_update(queue, app, employer_response=True)
    assert first.status == "employer_response_received"
    assert first == export_tracker_update(queue, app, employer_response=True)


def test_cv_request_requires_description_and_rejects_stale_description(workspace):
    queue, repo, _ = workspace
    publish(repo, job("missing-detail", description=None, availability="open"))
    (app,) = queue.add(["missing-detail"])
    with pytest.raises(QueueError, match="description missing"):
        queue.preparation_request(app.id, ["employment"], ["cv"], [])
    publish(repo, job("missing-detail", description="First full description"))
    req = queue.preparation_request(app.id, ["employment"], ["cv"], [])
    publish(repo, job("missing-detail", description="Changed full description"))
    with pytest.raises(QueueError, match="description missing or changed"):
        queue.register_materials(
            app.id, 0, PreparationResponse(source_request_id=req.request_id, cv_content="CV")
        )


def test_cv_request_rejects_missing_vacancy_identity(workspace):
    queue, repo, _ = workspace
    publish(repo, job("missing-title", score=70).model_copy(update={"title": None}))
    (app,) = queue.add(["missing-title"])
    with pytest.raises(QueueError, match="employer and title"):
        queue.preparation_request(app.id, ["employment"], ["cv"], [])


def test_rebind_legacy_missing_description_preserves_copy_and_rejects_old_request(workspace):
    queue, app, new, plan = native_setup(workspace)
    body = new.model_dump(mode="json", exclude={"request_id", "request_fingerprint"})
    body["vacancy"]["description"] = None
    digest = fingerprint(body)
    old = PreparationRequest.model_validate(
        body | {"request_id": digest, "request_fingerprint": digest}
    )
    with queue.repo.db as db:
        db.execute(
            "INSERT INTO application_requests VALUES (?, ?, ?)",
            (old.request_id, app.id, old.model_dump_json()),
        )
    reservation = plan_native(
        queue.repo,
        app.id,
        0,
        "protected-master",
        plan.model_copy(update={"source_request_id": old.request_id}),
    )
    begin_copy(queue.repo, app.id, 1)
    bound = bind_copy(queue.repo, app.id, 1, synthetic_copy(reservation))
    recovered = rebind_recovered_description(queue, app.id, 1, new.request_id)
    assert recovered["source_request_id"] == new.request_id
    assert recovered["copy"] == bound["copy"]
    assert rebind_recovered_description(queue, app.id, 1, new.request_id) == recovered
    assert queue.load_request(app.id, old.request_id) == old
    assert queue.repo.get(app.id).materials_version is None
    with pytest.raises(QueueError, match="different native preparation"):
        plan_native(
            queue.repo,
            app.id,
            0,
            "protected-master",
            plan.model_copy(update={"source_request_id": old.request_id}),
        )
