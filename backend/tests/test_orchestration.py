import hashlib
import json
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.integrations.hiringcafe import ProviderError
from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.candidate import CandidateBundle
from hiringcafe_autoapply.models.materials import ATSReport, ATSStage
from hiringcafe_autoapply.models.native_cv import (
    CopyIdentity,
    CopyPlanInput,
    NativeHostedDraft,
    NativeHostedResponse,
    seal_native,
)
from hiringcafe_autoapply.models.orchestration import RESPONSE_HEADERS
from hiringcafe_autoapply.services.application_browser import save_observation, vacancy_identity
from hiringcafe_autoapply.services.application_catalog import CandidateCatalog, VacancyCatalog
from hiringcafe_autoapply.services.application_history import HEADERS
from hiringcafe_autoapply.services.application_queue import ApplicationQueue
from hiringcafe_autoapply.services.application_submission import ScreeningAnswer, record_answer
from hiringcafe_autoapply.services.discovery import FAMILIES
from hiringcafe_autoapply.services.materials import write_docx, write_pdf
from hiringcafe_autoapply.services.native_cv import begin_copy, bind_copy, plan_native
from hiringcafe_autoapply.services.orchestration import (
    bind_bridge_ats_digest,
    cycle,
    enqueue_discovered,
    read_json,
    run,
    runner_lock,
    safe_write,
    stage_hosted_sheet,
)
from hiringcafe_autoapply.services.quality import evaluate_quality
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

FIXTURE = Path(__file__).parent / "fixtures/chatgpt_handoff.json"


def make_response(request, status, payload, error=None):
    response = {
        "version": 1,
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "kind": request["kind"],
        "published_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "status": status,
        "payload": payload,
        "error_code": error,
    }
    return response | {"response_id": fingerprint(response)}


def make_settings(tmp_path):
    return Settings(
        _env_file=None,
        database_path=tmp_path / "vacancies.sqlite3",
        application_database_path=tmp_path / "applications.sqlite3",
        candidate_database_path=tmp_path / "candidate.sqlite3",
        orchestration_directory=tmp_path / "orchestration",
        application_tracker_spreadsheet_id="test-sheet",
        google_cv_document_id="test-master",
    )


def get_request(directory, kind):
    return next(
        value
        for path in (directory / "outbox").glob("*.json")
        if (value := read_json(path))["kind"] == kind
    )


def run_synthetic_preparation_chain(monkeypatch, tmp_path, partial_coverage, flow_hook=None):
    pytest.importorskip("docx")
    pytest.importorskip("pypdf")
    pytest.importorskip("reportlab")
    monkeypatch.chdir(tmp_path)
    settings = make_settings(tmp_path)
    folder = settings.orchestration_directory
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.read_sheet_range",
        lambda *_, **__: [list(HEADERS)],
    )
    source = read_json(FIXTURE)
    run_data = source["runs"][0]
    run_data["run_timestamp"] = datetime.now(UTC).isoformat()
    job_data = run_data["vacancies"][0]["job"]
    job_data["suitability_score"] = None
    job_data["description"] = "Build and test software."
    observation = run_data["vacancies"][0]
    run_data["coverage"] = {
        "vacancy_count": 1,
        "verification_limitations": [],
        "searches": [
            {
                "discovery_source": kind,
                "query": key,
                "status": "complete",
                "matches": int(
                    (kind, key) == (observation["discovery_source"], observation["query"])
                ),
            }
            for kind, key in (
                [
                    ("public", f"{family}/{scope}")
                    for family in FAMILIES
                    for scope in ("london-hybrid", "uk-remote")
                ]
                + [(kind, kind) for kind in ("saved_search", "saved_job", "talent_agent")]
            )
        ],
    }
    if partial_coverage:
        run_data["coverage"]["searches"][1]["status"] = "not_run"
        run_data["coverage"]["searches"][1]["matches"] = None
    fixture = tmp_path / "discovery.json"
    safe_write(fixture, source)
    with closing(open_candidate_database(settings.candidate_database_path)) as connection:
        CandidateRepository(connection).import_records(
            CandidateBundle.model_validate(
                {
                    "version": 1,
                    "records": [
                        {
                            "id": "profile",
                            "kind": "profile",
                            "full_name": "Synthetic Candidate",
                            "phone": "00000000000",
                            "email": "applicant@example.invalid",
                            "verification": "self_reported",
                            "source": {"kind": "candidate"},
                            "updated_at": datetime.now(UTC).isoformat(),
                        }
                    ],
                }
            ).records
        )
    first = cycle(settings, folder, input_path=fixture, evidence=["profile"])
    if partial_coverage:
        assert first["discovery"]["current_coverage_status"] == "partial"
        assert any(issue["stage"] == "discovery" for issue in first["issues"])
    assert first["counts"]["enqueued"] == 1 and first["counts"]["ready_for_approval"] == 0
    if flow_hook:
        flow_hook("discovered", settings)
    wanted = get_request(folder, "suitability")
    safe_write(
        folder / "inbox/assessment.json",
        make_response(
            wanted,
            "completed",
            {
                "vacancy_fingerprint": wanted["payload"]["vacancy_fingerprint"],
                "score": 82,
                "skills_gaps": [],
            },
        ),
    )
    with (
        closing(open_database(settings.database_path)) as vacancy_db,
        closing(
            open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)
        ) as app_db,
    ):
        repo = ApplicationRepository(app_db)
        queue = ApplicationQueue(
            repo, VacancyCatalog(vacancy_db), CandidateCatalog(None), max_age=timedelta(days=7)
        )
        app = repo.get(1)
        assert app.history_status == "unknown"
        if flow_hook:
            flow_hook("history", settings)
            assert repo.get(1).history_status == "clear"
        else:
            queue.reconcile(1, "clear", "Synthetic analyst cleared history")
        job, _ = queue.vacancies.resolve(app.hiringcafe_id)
        target = "https://jobs.greenhouse.io/synthetic/jobs/42"
        save_observation(
            repo,
            1,
            {
                "vacancy_fingerprint": vacancy_identity(job),
                "availability": "open",
                "title_matches": True,
                "employer_matches": True,
                "form_accessible": True,
                "authentication": "not_observed",
                "platform": "greenhouse",
                "browser_blockers": [],
                "destination": target,
                "destination_fingerprint": fingerprint(target),
                "native_submission_forms": [{"fingerprint": fingerprint(target)}],
                "fields": [
                    {
                        "id": "browser-" + "1" * 20,
                        "type": "email",
                        "label": "Email",
                        "requirement": "required",
                        "category": "email",
                        "candidate_input": False,
                    }
                ],
            },
        )
        record_answer(
            repo,
            1,
            ScreeningAnswer(
                question_id="location_fit", value="confirmed", source="Synthetic candidate"
            ),
        )
    if flow_hook:
        flow_hook("answers", settings)
    second = cycle(settings, folder, input_path=fixture, evidence=["profile"])
    assert second["hosted_responses"][0]["status"] == "completed"
    task = get_request(folder, "preparation")
    prep = task["payload"]["preparation"]
    cv = "Synthetic Candidate\napplicant@example.invalid\n+44 7700 900123\nSummary"
    exports = folder / "exports" / task["request_id"]
    exports.mkdir(parents=True)
    write_docx(exports / "cv.docx", cv, cv=True)
    write_pdf(exports / "cv.pdf", cv, cv=True)
    (exports / "cv.txt").write_text(cv, encoding="utf-8")
    stage = ATSStage(
        source_text_fingerprint=fingerprint(cv),
        assessed_text_fingerprint=fingerprint(cv),
        structure_score=85,
        keyword_match_rate=20,
        matched_keywords=[],
        missing_keywords=[],
        recommendations=[],
    ).model_dump(mode="json")
    with closing(
        open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)
    ) as app_db:
        repo = ApplicationRepository(app_db)
        plan = CopyPlanInput(
            source_request_id=prep["request_id"],
            master_document_id="test-master",
            master_revision="rev-1",
            source_fingerprint=fingerprint("master"),
            folder_id="folder",
        )
        reserved = plan_native(repo, 1, 0, "test-master", plan)
        assert begin_copy(repo, 1, 1)["copy_permitted"]
        identity = CopyIdentity(
            document_id="test-copy",
            document_url="https://docs.google.com/document/d/test-copy/edit",
            title=reserved["title"],
            folder_id="folder",
            private=True,
            mime_type="application/vnd.google-apps.document",
        )
        bind_copy(repo, 1, 1, identity)
    native = seal_native(
        NativeHostedDraft.model_validate(
            {
                "source_request_id": prep["request_id"],
                "cv_content": cv,
                "claim_evidence": [{"text": "Synthetic Candidate", "evidence_ids": ["profile"]}],
                "native_document": {
                    **plan.model_dump(exclude={"folder_id", "source_request_id"}),
                    "copy_identity": identity.model_dump(),
                    "edited_revision": "rev-2",
                    "final_ats_fingerprint": fingerprint(stage),
                    "export_fingerprints": {
                        ext: hashlib.sha256((exports / f"cv.{ext}").read_bytes()).hexdigest()
                        for ext in ("docx", "pdf", "txt")
                    },
                },
            }
        )
    ).model_dump(mode="json")
    document = {
        "documentId": "test-copy",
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
    monkeypatch.setattr(
        "hiringcafe_autoapply.integrations.google_docs.read_document", lambda *_: document
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.quality.read_document", lambda *_: document)
    ats = {
        "version": 1,
        "provider": "ats_resume_checker",
        "source_request_id": prep["request_id"],
        "job_description_fingerprint": fingerprint(prep["vacancy"]["description"]),
        "materials_fingerprint": fingerprint(native),
        "initial": stage,
        "final": stage,
        "bullet_review": {"average_score": 85, "common_issues": [], "formula": "Action"},
    }
    sealed_native = NativeHostedResponse.model_validate(native)
    sealed_ats = ATSReport.model_validate(
        ats | {"materials_fingerprint": native["response_fingerprint"]}
    )
    assert bind_bridge_ats_digest(
        sealed_ats, sealed_native, verified_manifest=True
    ).materials_fingerprint == fingerprint(native)
    assert sealed_ats.materials_fingerprint == native["response_fingerprint"]
    with pytest.raises(QueueError, match="materials fingerprint"):
        bind_bridge_ats_digest(sealed_ats, sealed_native, verified_manifest=False)
    with pytest.raises(QueueError, match="materials fingerprint"):
        bind_bridge_ats_digest(
            sealed_ats.model_copy(update={"materials_fingerprint": "0" * 64}),
            sealed_native,
            verified_manifest=True,
        )
    safe_write(
        folder / "inbox/materials.json",
        make_response(task, "completed", {"native_response": native, "ats_report": ats}),
    )
    third = cycle(settings, folder, input_path=fixture, evidence=["profile"])
    assert {row["status"] for row in third["hosted_responses"]} == {"completed", "replay"}
    assert read_json(folder / "review.json")["applications"][0]["quality"] == "needs_review"
    with (
        closing(open_database(settings.database_path)) as vacancy_db,
        closing(
            open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)
        ) as app_db,
    ):
        queue = ApplicationQueue(
            ApplicationRepository(app_db),
            VacancyCatalog(vacancy_db),
            CandidateCatalog(None),
            max_age=timedelta(days=7),
        )
        from hiringcafe_autoapply.services.orchestration import assess_registered_cv
        from hiringcafe_autoapply.services.quality import quality_status

        # The actual evaluator persists quality immediately after registration.
        # This legacy fixture lacks a durable evidence review, so it must stay gated.
        assert assess_registered_cv(settings, queue, task["request_id"]) == "needs_review"
        quality = quality_status(queue, queue.repo.get(1))
        assert quality["outcome"] == "needs_review"
        assert quality["evidence_reviewed"] is False
        assert queue.repo.get(1).approved_version is None
        assert (
            evaluate_quality(queue, settings, 1, 1, evidence_reviewed=True)["outcome"] == "passed"
        )
    final = cycle(settings, folder, input_path=fixture, evidence=["profile"])
    assert final["submissions"] == 0 and final["counts"]["ready_for_approval"] == 1
    (review,) = read_json(folder / "review.json")["applications"]
    assert review["proposed_tracker_update"]["status"] == "materials_prepared"
    assert review["materials_url"].endswith("/test-copy/edit")
    replay = cycle(settings, folder, input_path=fixture, evidence=["profile"])
    assert all(item["status"] == "replay" for item in replay["hosted_responses"])
    with closing(
        open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)
    ) as db:
        assert db.execute("SELECT count(*) FROM application_materials").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM application_quality").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM submission_attempts").fetchone()[0] == 0
    return settings


@pytest.mark.parametrize("partial_coverage", [False, True])
def test_synthetic_hosted_cycle_prepares_and_replays_to_candidate_review(
    monkeypatch, tmp_path, partial_coverage
):
    run_synthetic_preparation_chain(monkeypatch, tmp_path, partial_coverage)


def test_bridge_receives_after_discovery_network_failure(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    calls = []

    def unavailable(*args, **kwargs):
        raise ProviderError("fixture offline")

    def receive_only(queue, config, client, worker, *, publish_pending):
        calls.append((worker, publish_pending))
        return {"responses": [{"row": 2, "status": "replay"}], "publication": []}

    monkeypatch.setattr("hiringcafe_autoapply.services.orchestration.read_queue", unavailable)
    monkeypatch.setattr("hiringcafe_autoapply.services.orchestration.read_sheet_range", unavailable)
    monkeypatch.setattr(
        "hiringcafe_autoapply.integrations.google_bridge.connect_bridge",
        lambda _: nullcontext(object()),
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.sync_bridge", receive_only)
    report = cycle(
        settings, settings.orchestration_directory, bridge_worker="hosted-chatgpt", browser_budget=0
    )
    assert calls == [("hosted-chatgpt", "preparation_only")]
    assert report["managed_bridge"]["responses"][0]["status"] == "replay"
    assert report["submissions"] == 0 and report["status"] == "degraded"


def test_watch_lock_interruption_and_restart(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    argument = SimpleNamespace(
        command="orchestration-run",
        input=None,
        read_response_tab=False,
        browser_budget=0,
        refresh_quality=False,
        evidence=[],
        watch=True,
    )
    folder = settings.orchestration_directory
    with runner_lock(folder), pytest.raises(QueueError, match="holds the lock"):
        with runner_lock(folder):
            pytest.fail("second runner acquired the lock")
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.cycle", lambda *_, **__: {"status": "healthy"}
    )

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr("hiringcafe_autoapply.services.orchestration.sleep", interrupt)
    assert run(settings, argument, lambda _: None) == 130
    assert read_json(folder / "runner-state.json")["status"] == "interrupted"
    argument.watch = False
    emitted = []
    assert run(settings, argument, emitted.append) == 0
    assert emitted == [{"status": "healthy"}]


def test_read_only_response_channel_checks_document_and_row_fingerprints(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    folder = settings.orchestration_directory
    response = make_response(
        {"request_id": "a" * 64, "request_fingerprint": "a" * 64, "kind": "screening"},
        "blocked",
        {},
        "plugin_unavailable",
    )
    row = [
        "1",
        response["response_id"],
        response["request_id"],
        response["request_fingerprint"],
        "screening",
        response["published_at"],
        "https://docs.google.com/document/d/hosted-response/edit",
        fingerprint({}),
        "blocked",
        "plugin_unavailable",
    ]
    reads = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.read_document",
        lambda _, doc_id: reads.append(doc_id) or {},
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.read_paragraphs",
        lambda _: [{"text": json.dumps(response)}],
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.read_sheet_range",
        lambda *_, **__: [list(RESPONSE_HEADERS), row],
    )
    assert stage_hosted_sheet(settings, folder) == 1
    assert stage_hosted_sheet(settings, folder) == 0
    assert reads == ["hosted-response"]
    row[7] = "b" * 64
    with pytest.raises(QueueError, match="differs"):
        stage_hosted_sheet(settings, folder)


def test_inspection_target_requires_evidence_and_excludes_protected(tmp_path, monkeypatch):
    from hiringcafe_autoapply.services.orchestration import inspection_target

    app = SimpleNamespace(id=87, hiringcafe_id="fixture")
    job = SimpleNamespace(
        employer="Example",
        canonical_application_url=None,
        hiringcafe_url="https://hiringcafe.com/job/fixture",
    )
    queue = SimpleNamespace(repo=None)
    old = datetime.now(UTC) - timedelta(days=2)
    source = "https://example.com/jobs/fixture"
    destination = "https://example.com/jobs/fixture/apply"
    observation = {
        "observed_at": old.isoformat(),
        "hiringcafe_id": "fixture",
        "title_matches": True,
        "employer_matches": True,
        "requisition": "matches",
        "requested_destination": source,
        "destination": destination,
        "visited": [source, destination],
        "destination_fingerprint": fingerprint(destination),
        "vacancy_fingerprint": "fixture",
        "reference": job.hiringcafe_url,
        "source": "employer_careers",
    }
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.latest_observation", lambda *args: observation
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.vacancy_identity", lambda *args: "fixture"
    )
    assert str(inspection_target(queue, tmp_path, app, job).url) == source
    observation["observed_at"] = datetime.now(UTC).isoformat()
    assert inspection_target(queue, tmp_path, app, job) is None
    observation["observed_at"] = old.isoformat()
    observation["title_matches"] = False
    assert inspection_target(queue, tmp_path, app, job) is None
    observation["title_matches"] = True
    observation["visited"] = []
    assert inspection_target(queue, tmp_path, app, job) is None
    observation["visited"] = [source]
    job.employer = "NCC Group"
    assert str(inspection_target(queue, tmp_path, app, job).url) == source


def test_inconclusive_destination_retries_without_research_and_honours_rate_limit(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from hiringcafe_autoapply.services.orchestration import inspection_target, safe_write

    app = SimpleNamespace(id=41, hiringcafe_id="fixture")
    job = SimpleNamespace(
        canonical_application_url=None,
        application_url=None,
        hiringcafe_url="https://hiringcafe.com/job/fixture",
        employer="Example",
    )
    url = "https://jobs.example.com/42"
    stamp = datetime.now(UTC)
    current = {
        "availability": "unknown",
        "observed_at": (stamp - timedelta(minutes=16)).isoformat(),
        "vacancy_fingerprint": "fixture",
        "browser_blockers": [],
    }
    module = "hiringcafe_autoapply.services.orchestration."
    monkeypatch.setattr(module + "latest_observation", lambda *_: current)
    monkeypatch.setattr(module + "vacancy_identity", lambda *_: "fixture")
    monkeypatch.setattr(module + "instant", lambda: stamp)
    path = tmp_path / "destinations" / "41.json"
    safe_write(
        path,
        {"hiringcafe_id": "fixture", "url": url, "reference": url, "source": "employer_job_board"},
    )
    import os

    old = (stamp - timedelta(hours=2)).timestamp()
    os.utime(path, (old, old))
    assert str(inspection_target(SimpleNamespace(repo=None), tmp_path, app, job).url) == url
    current["observed_at"] = (stamp - timedelta(minutes=1)).isoformat()
    assert inspection_target(SimpleNamespace(repo=None), tmp_path, app, job) is None
    current["observed_at"] = (stamp - timedelta(hours=2)).isoformat()
    current["http_status"] = 429
    assert inspection_target(SimpleNamespace(repo=None), tmp_path, app, job) is None
    current["http_status"] = 200
    safe_write(
        tmp_path / "destination-attempts" / "41.json",
        {
            "rate_limited_until": (stamp + timedelta(hours=1)).isoformat(),
            "rate_limited_host": "jobs.example.com",
        },
    )
    assert inspection_target(SimpleNamespace(repo=None), tmp_path, app, job) is None


def test_enqueue_discovered_batches_and_isolates_identity_conflict():
    from hiringcafe_autoapply.storage.application_repository import QueueError

    class Queue:
        calls = []

        def add(self, identifiers):
            self.calls.append(tuple(identifiers))
            if 17 in identifiers:
                raise QueueError("identity conflict")
            return [SimpleNamespace(id=identifier) for identifier in identifiers]

    queue = Queue()
    enqueued, conflicts = enqueue_discovered(queue, list(range(101)))
    assert enqueued == set(range(101)) - {17}
    assert conflicts == [17]
    assert queue.calls[0] == tuple(range(50))
    assert queue.calls[-1] == (100,)


def test_enqueue_discovered_uses_one_transaction_per_full_batch():
    class Queue:
        calls = []

        def add(self, identifiers):
            self.calls.append(tuple(identifiers))
            return [SimpleNamespace(id=identifier) for identifier in identifiers]

    queue = Queue()
    enqueued, conflicts = enqueue_discovered(queue, list(range(101)))
    assert enqueued == set(range(101))
    assert conflicts == []
    assert [len(batch) for batch in queue.calls] == [50, 50, 1]


@pytest.mark.parametrize("due_form", [False, True])
@pytest.mark.parametrize("discovery_offline", [False, True])
def test_interest_link_resolution_is_part_of_verification_without_optional_recovery(
    tmp_path, monkeypatch, discovery_offline, due_form
):
    settings = make_settings(tmp_path)
    assert settings.public_detail_recovery_enabled is False
    calls = []

    def unavailable(*_, **__):
        raise ProviderError("Synthetic discovery outage")

    def resolve(*_):
        calls.append("resolve_selected_interest")
        return {"status": "completed", "attempted": 1, "staged": 1}

    def consume(*_, limit):
        calls.append(("verify_queued_link", limit))
        return 1, [{"application_id": 1, "status": "verified_handoff_staged"}]

    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.read_sheet_range",
        lambda *_, **__: [list(HEADERS)],
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.resolve_direct_candidates", resolve
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.consume_candidates", consume
    )
    inspected = []
    from hiringcafe_autoapply.services import orchestration as o

    monkeypatch.setattr(o, "inspection_queue", lambda *a, **kw: [])
    if due_form:
        from hiringcafe_autoapply.services import orchestration as o

        row = {"application": SimpleNamespace(id=999, state="queued", history_status="clear"),
               "vacancy": SimpleNamespace(availability="open"), "issues": []}
        monkeypatch.setattr(o, "inspection_queue", lambda *a, **kw: [row])
        monkeypatch.setattr(o, "inspection_target", lambda *a, **kw: object())
        monkeypatch.setattr(o, "inspect_if_due", lambda *a: inspected.append(999) or True)
    fixture = FIXTURE
    if discovery_offline:
        monkeypatch.setattr("hiringcafe_autoapply.services.orchestration.read_queue", unavailable)
        fixture = None
    report = cycle(settings, settings.orchestration_directory, input_path=fixture, browser_budget=2)
    assert calls == ["resolve_selected_interest", ("verify_queued_link", 1 if due_form else 2)]
    assert inspected == ([999] if due_form else [])
    assert report["public_detail_recovery"]["direct_employer_links"]["staged"] == 1
    assert report["submissions"] == 0


@pytest.mark.parametrize("pending", ["awaiting_cv_grant", "awaiting_cv_registration", "failure"])
def test_targeted_cv_retries_are_bounded_and_keep_broad_deadline(tmp_path, monkeypatch, pending):
    from hiringcafe_autoapply.services import orchestration as o

    settings = make_settings(tmp_path)
    argument = SimpleNamespace(
        command="orchestration-run",
        input=None,
        read_response_tab=False,
        browser_budget=0,
        refresh_quality=False,
        evidence=[],
        watch=True,
        bridge_worker="hosted-chatgpt",
        bridge_receive_only=False,
    )
    clock = [0.0]
    broad, targeted, waits = [], [], []
    did = "a" * 64
    monkeypatch.setattr(o, "monotonic", lambda: clock[0])
    monkeypatch.setattr(o, "cv_handoff_wake", lambda *_: did)
    monkeypatch.setattr(o, "current_cv_handoff", lambda *_: did)

    def cycle(*_, **__):
        broad.append(clock[0])
        return {"status": "healthy"}

    def advance(*args):
        assert args[1] == did
        targeted.append(clock[0])
        if pending == "failure":
            raise OSError("Synthetic transient failure")
        return {"status": pending}

    def wait(directory, stop, seconds, *_):
        waits.append(seconds)
        if len(waits) == 1:
            clock[0] = 1.0
            return "worker_bridge_changed"
        if len(waits) == 2:
            # A claim write can echo a wake, but must not skip the retry backoff.
            return "worker_bridge_changed"
        if len(waits) == 6:
            stop.write_text("{}")
            return "stop_requested"
        clock[0] += seconds
        return "interval_elapsed"

    monkeypatch.setattr(o, "cycle", cycle)
    monkeypatch.setattr(o, "advance_cv_handoff", advance)
    monkeypatch.setattr(o, "wait_for_cycle", wait)
    assert o.run(settings, argument, lambda _: None) == 0
    assert targeted == [1.0, 11.0, 31.0]
    assert broad == [0.0, 900.0]
    assert waits == [900.0, 10.0, 10.0, 20.0, 869.0, 900.0]


@pytest.mark.parametrize("wake", ["worker_bridge_changed", "cv_handoff_retry"])
def test_due_broad_reconciliation_takes_priority_over_targeted_cv(tmp_path, monkeypatch, wake):
    from hiringcafe_autoapply.services import orchestration as o

    settings = make_settings(tmp_path)
    argument = SimpleNamespace(
        command="orchestration-run",
        input=None,
        read_response_tab=False,
        browser_budget=0,
        refresh_quality=False,
        evidence=[],
        watch=True,
        bridge_worker="hosted-chatgpt",
        bridge_receive_only=False,
    )
    clock, calls = [0.0], []
    monkeypatch.setattr(o, "monotonic", lambda: clock[0])
    monkeypatch.setattr(o, "cv_handoff_wake", lambda *_: pytest.fail("Due broad deadline"))
    monkeypatch.setattr(o, "advance_cv_handoff", lambda *_: pytest.fail("Due broad deadline"))

    def cycle(*_, **__):
        calls.append(clock[0])
        return {"status": "healthy"}

    def wait(directory, stop, seconds, *_):
        if len(calls) == 1:
            clock[0] = 900.0
            return wake
        stop.write_text("{}")
        return "stop_requested"

    monkeypatch.setattr(o, "cycle", cycle)
    monkeypatch.setattr(o, "wait_for_cycle", wait)
    assert o.run(settings, argument, lambda _: None) == 0
    assert calls == [0.0, 900.0]
