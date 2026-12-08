import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from hiringcafe_autoapply.cli import main
from hiringcafe_autoapply.integrations.hiringcafe import ProviderError
from hiringcafe_autoapply.models.handoff import QUEUE_COLUMNS, HandoffBundle, SearchCoverage
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.discovery import FAMILIES
from hiringcafe_autoapply.services.sync import last_sync, queue_bundle, reconcile
from hiringcafe_autoapply.storage.database import open_database
from hiringcafe_autoapply.storage.job_repository import JobRepository


def test_bounded_search_is_not_exhaustive():
    bounded = SearchCoverage(
        discovery_source="public",
        query="software/uk-remote",
        status="partial",
        matches=25,
        result_scope="bounded",
    )
    assert bounded.result_scope == "bounded"


FIXTURE = Path(__file__).parent / "fixtures" / "chatgpt_handoff.json"


@pytest.fixture
def payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def repository(tmp_path):
    with closing(open_database(tmp_path / "jobs.sqlite3")) as connection:
        yield JobRepository(connection)


def make_sheet(payload):
    rows = [list(QUEUE_COLUMNS)]
    for run in payload["runs"]:
        prefix = [payload["version"], run["run_id"], run["run_timestamp"]]
        rows.append([*prefix, "run", "", "", "", "", json.dumps(run["coverage"])])
        for vacancy in run["vacancies"]:
            job = vacancy["job"]
            body = {"job": job, "verified_fields": vacancy.get("verified_fields", [])}
            rows.append(
                [
                    *prefix,
                    "vacancy",
                    vacancy["discovery_source"],
                    vacancy["query"],
                    job["hiringcafe_id"],
                    json.dumps(body),
                ]
            )
    return rows


def import_json(payload, repository):
    return reconcile(repository, "json", lambda _: HandoffBundle.model_validate(payload))


def test_google_sync_and_replay(payload, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HIRINGCAFE_DATABASE_PATH", str(tmp_path / "cli.sqlite3"))

    def fake_queue(settings, *, authorize=False, header_only=False):
        rows = make_sheet(payload)
        return rows[:1] if header_only else rows

    monkeypatch.setattr("hiringcafe_autoapply.cli.read_queue", fake_queue)
    assert main(["check-google-connection"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "connected"
    for _ in range(2):
        assert main(["sync-jobs"]) == 2
        report = json.loads(capsys.readouterr().out)
        assert (report["imported_rows"], report["unique_vacancies"], report["invalid_rows"]) == (
            1,
            1,
            0,
        )
    assert main(["sync-status"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "partial"
    assert main(["export"]) == 0
    (record,) = json.loads(capsys.readouterr().out)
    assert record["suitability_score"] == 82
    assert record["availability"] == "open"
    assert record["requisition_verified"] is True
    assert record["application_url"] == "https://example.invalid/jobs/backend-42"
    assert len(record["discoveries"]) == 1
    assert record["discoveries"][0]["last_seen"] == "2026-11-28T07:00:00.000000+00:00"


def test_recovery_run_supplements_prior_observation_without_duplicate(payload, repository):
    original = payload["runs"][0]
    recovery = deepcopy(original)
    recovery["run_id"] = "synthetic-recovery"
    recovery["run_timestamp"] = "2026-11-28T08:00:00Z"
    recovery["vacancies"][0]["discovery_source"] = "saved_job"
    recovery["vacancies"][0]["query"] = "saved"
    recovery["coverage"]["searches"] = [
        {
            "discovery_source": "saved_job",
            "query": "saved",
            "status": "partial",
            "matches": 1,
            "result_scope": "bounded",
        }
    ]
    assert import_json(payload, repository).unique_vacancies == 1
    payload["runs"].append(recovery)
    first = import_json(payload, repository)
    history = repository.export()[0]["discoveries"]
    assert first.unique_vacancies == 1 and first.invalid_rows == 0
    assert len(history) == 2
    assert first.current_coverage_status == "partial"
    assert first.coverage_checks[-1]["bounded_searches"][0]["observed"] == 1
    assert len(first.coverage_checks[-1]["recovery_public_keys"]) == 20
    import_json(payload, repository)
    assert repository.export()[0]["discoveries"] == history
    with pytest.raises(ValueError):
        SearchCoverage(
            discovery_source="public",
            query="software/uk-remote",
            status="complete",
            result_scope="bounded",
        )


def test_json_handoff_cli_and_legacy_import(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HIRINGCAFE_DATABASE_PATH", str(tmp_path / "cli.sqlite3"))
    assert main(["--input", str(FIXTURE), "sync-jobs"]) == 2
    assert json.loads(capsys.readouterr().out)["source"] == "json"
    legacy = FIXTURE.with_name("hiringcafe_jobs.json")
    assert main(["--input", str(legacy), "discover"]) == 2
    assert json.loads(capsys.readouterr().out)["invalid_rows"] == 0


def test_verified_changes_preserve_local_state_and_unverified_fields(payload, repository):
    repository.upsert(
        Job(
            hiringcafe_id="synthetic-backend",
            discovery_source="saved_job",
            title="My title",
            employer="Example Systems",
            location="My location",
            processing_status="secondary",
            suitability_score=90,
            manual_overrides={"title": "My title"},
            availability="closed",
            last_verified_at="2026-11-28T06:58:00Z",
        ),
        "saved",
    )
    vacancy = payload["runs"][0]["vacancies"][0]
    vacancy["verified_fields"].extend(["title", "description"])
    vacancy["job"]["last_verified_at"] = "2026-11-28T06:59:00Z"
    report = import_json(payload, repository)
    assert report.imported_rows == 1
    result = repository.get("synthetic-backend")
    assert result.title == "My title"
    assert result.location == "My location"
    assert result.description.startswith("Build Python")
    assert result.availability == "open"
    assert result.processing_status == "secondary"
    assert result.suitability_score == 90
    assert result.manual_overrides == {"title": "My title"}
    assert len(repository.export()[0]["discoveries"]) == 2


def test_newer_verified_description_and_stale_close(payload, repository):
    import_json(payload, repository)
    updated = deepcopy(payload)
    (run,) = updated["runs"]
    run["run_id"] = "synthetic-noon"
    run["run_timestamp"] = "2026-11-28T12:00:00Z"
    (vacancy,) = run["vacancies"]
    vacancy["verified_fields"] = ["description", "availability"]
    vacancy["job"].update(
        description="Updated and verified",
        last_verified_at="2026-11-28T11:55:00Z",
        availability="closed",
    )
    assert import_json(updated, repository).imported_rows == 1
    import_json(payload, repository)
    result = repository.get("synthetic-backend")
    assert result.description == "Updated and verified"
    assert result.availability == "closed"


def test_alias_dedup_and_employer_scope(payload, repository):
    (run,) = payload["runs"]
    for job_id, company in [("alias", "Example Systems"), ("other", "Other Employer")]:
        alias = deepcopy(run["vacancies"][0])
        alias["job"].update(hiringcafe_id=job_id, employer=company)
        alias["job"].pop("canonical_application_url")
        alias["verified_fields"] = ["employer_requisition_id"]
        run["vacancies"].append(alias)
    run["coverage"]["vacancy_count"] = 3
    report = import_json(payload, repository)
    assert report.imported_rows == 3
    assert report.unique_vacancies == 2
    assert repository.get("alias") == repository.get("synthetic-backend")
    assert repository.get("other").employer == "Other Employer"


def test_malformed_rows_and_missing_columns(payload, repository):
    values = make_sheet(payload)
    good = values[-1]
    values.extend(
        [
            [3, *good[1:]],
            [*good[:-1], "{broken"],
            [2, "missing-manifest", *good[2:]],
            [2, *good[1:6], "mismatched-id", good[-1]],
        ]
    )
    report = reconcile(repository, "google_sheets", lambda report: queue_bundle(values, report))
    assert report.status == "partial"
    assert report.invalid_rows == 4
    assert report.imported_rows == 1
    assert report.vacancy_rows == 5

    values[0].pop()
    failed = reconcile(repository, "google_sheets", lambda report: queue_bundle(values, report))
    assert failed.status == "failed"
    assert last_sync(repository)["issues"] == [
        "HiringCafe Queue row 1 must match the nine contract headers in order"
    ]
    assert len(repository.list_jobs()) == 1


def test_unavailable_queue_recorded_without_import(repository):
    def unavailable(report):
        raise ProviderError("Google Sheets access denied")

    result = reconcile(repository, "google_sheets", unavailable)
    assert result.status == "failed"
    assert last_sync(repository)["status"] == "failed"
    assert repository.list_jobs() == []


def test_verified_empty_run_is_complete(payload, repository):
    (run,) = payload["runs"]
    searches = [
        {
            "discovery_source": "public",
            "query": f"{family}/{scope}",
            "status": "complete",
            "matches": 0,
        }
        for family in FAMILIES
        for scope in ("london-hybrid", "uk-remote")
    ]
    searches.extend(
        {"discovery_source": source, "query": source, "status": "complete", "matches": 0}
        for source in ("saved_search", "saved_job", "talent_agent")
    )
    run["vacancies"] = []
    run["coverage"] = {"searches": searches, "vacancy_count": 0, "verification_limitations": []}
    report = import_json(payload, repository)
    assert report.status == "complete"
    assert report.imported_rows == 0
    assert report.issues == []
    searches[0].pop("matches")
    searches[1]["matches"] = 1
    report = import_json(payload, repository)
    assert report.status == "partial"
    assert len(report.coverage_checks[0]["count_mismatches"]) == 2
    assert report.current_coverage_status == "partial"
    later = deepcopy(run)
    later["run_id"] = "verified-later"
    later["run_timestamp"] = "2026-11-29T07:00:00Z"
    later["coverage"]["searches"][0]["matches"] = 0
    later["coverage"]["searches"][1]["matches"] = 0
    payload["runs"].append(later)
    report = import_json(payload, repository)
    assert report.status == "partial" and report.current_coverage_status == "complete"
    values = make_sheet(payload)
    values.append([3, "unrecognised"])
    report = reconcile(repository, "google_sheets", lambda report: queue_bundle(values, report))
    assert report.current_coverage_status == "partial"


def test_conflicting_duplicate_does_not_discard_local_state(payload, repository):
    repository.upsert(
        Job(
            hiringcafe_id="synthetic-backend",
            discovery_source="public",
            processing_status="priority",
        ),
        "software",
    )
    repository.upsert(
        Job(
            hiringcafe_id="local-alias",
            discovery_source="public",
            processing_status="secondary",
            canonical_application_url="https://example.invalid/jobs/backend-42",
        ),
        "software",
    )
    report = import_json(payload, repository)
    assert (report.imported_rows, report.invalid_rows) == (0, 1)
    assert repository.get("synthetic-backend").processing_status == "priority"
    assert repository.get("local-alias").processing_status == "secondary"
