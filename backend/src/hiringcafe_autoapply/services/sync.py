import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from ..integrations.hiringcafe import ProviderError
from ..models.handoff import (
    QUEUE_COLUMNS,
    HandoffBundle,
    HandoffRun,
    RunCoverage,
    RunMetadata,
    SyncReport,
    VacancyObservation,
    VacancyPayload,
)
from ..models.job import Job, parse_vacancy
from ..storage.job_repository import JobRepository, LocalStateConflict
from .discovery import FAMILIES

logger = logging.getLogger(__name__)


def check_headers(values: list[list]) -> None:
    if not values or tuple(values[0]) != QUEUE_COLUMNS:
        raise ProviderError("HiringCafe Queue row 1 must match the nine contract headers in order")


def queue_bundle(values: list[list], report: SyncReport) -> HandoffBundle:
    check_headers(values)
    manifests: dict[str, HandoffRun] = {}
    conflicts: set[str] = set()
    observations = []
    for row_number, row in enumerate(values[1:], start=2):
        if all(cell is None or cell == "" for cell in row):
            continue
        if len(row) >= 4 and row[3] == "vacancy":
            report.vacancy_rows += 1
        try:
            version, run_id, stamp, kind, source, query, job_id, vacancy, coverage = row + [""] * (
                len(QUEUE_COLUMNS) - len(row)
            )
            if version != 2 or not isinstance(stamp, str):
                raise ValueError("Unsupported schema version")
            if kind == "run" and not any((source, query, job_id, vacancy)):
                run = HandoffRun(
                    run_id=run_id,
                    run_timestamp=stamp,
                    coverage=RunCoverage.model_validate_json(coverage),
                    vacancies=[],
                )
                prior = manifests.setdefault(run.run_id, run)
                if prior != run:
                    conflicts.add(run.run_id)
                    raise ValueError("Conflicting manifest")
            elif kind == "vacancy" and not coverage and isinstance(job_id, str) and job_id:
                payload = VacancyPayload.model_validate_json(vacancy)
                if payload.job.get("hiringcafe_id") != job_id:
                    raise ValueError("Vacancy ID mismatch")
                observation = VacancyObservation(
                    **payload.model_dump(), discovery_source=source, query=query
                )
                observations.append((row_number, run_id, stamp, observation.model_dump()))
            else:
                raise ValueError("Invalid record type or row layout")
        except (ValidationError, ValueError, TypeError):
            report.invalid_rows += 1
            report.issues.append(f"Queue row {row_number}: invalid record or schema version")
    for row_number, run_id, stamp, observation in observations:
        try:
            manifest = manifests.get(run_id)
            if manifest is None or run_id in conflicts:
                raise ValueError("Missing manifest")
            row_metadata = RunMetadata(
                run_id=run_id, run_timestamp=stamp, coverage=manifest.coverage
            )
            if manifest.run_timestamp != row_metadata.run_timestamp:
                raise ValueError("Run timestamp mismatch")
            manifest.vacancies.append(observation)
        except (ValidationError, ValueError, TypeError):
            report.invalid_rows += 1
            report.issues.append(f"Queue row {row_number}: missing or inconsistent run manifest")
    return HandoffBundle(
        platform="hiringcafe",
        version=2,
        runs=[run for key, run in manifests.items() if key not in conflicts],
    )


def read_handoff(path: Path) -> HandoffBundle:
    try:
        return HandoffBundle.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValidationError) as exc:
        raise ProviderError("Cannot read a valid version 2 HiringCafe handoff bundle") from exc


def verified_job(observation: VacancyObservation, run: HandoffRun) -> tuple[Job, set[str]]:
    raw = {
        field: value
        for field, value in observation.job.items()
        if field not in {"manual_overrides", "processing_status", "requisition_verified"}
        and value is not None
        and (not isinstance(value, str) or value.strip())
    }
    for field in ("discovered_at", "last_verified_at"):
        if field in raw and (not isinstance(raw[field], str) or "T" not in raw[field]):
            raise ValueError("Expected an ISO 8601 timestamp")
    raw.setdefault("discovered_at", run.run_timestamp)
    job = parse_vacancy(raw, observation.discovery_source)
    if observation.discovery_source == "detail" and job.hiringcafe_id != observation.query:
        raise ValueError("Detail query must be the HiringCafe ID")
    verified = set(observation.verified_fields)
    if (
        job.discovered_at > run.run_timestamp
        or (job.last_verified_at is not None and job.last_verified_at > run.run_timestamp)
        or (verified and job.last_verified_at is None)
        or any(getattr(job, field) is None for field in verified)
        or ("availability" in verified and job.availability == "unknown")
        or ("employer_requisition_id" in verified and not job.employer)
    ):
        raise ValueError("Inconsistent verification or timestamps")

    updates = {"requisition_verified": "employer_requisition_id" in verified}
    if "availability" not in verified:
        updates["availability"] = "unknown"
    if "canonical_application_url" in verified:
        updates["application_url"] = job.canonical_application_url
    else:
        # An observed Apply destination is a useful hint even before employer
        # verification; do not discard it or grant canonical identity from it.
        if job.canonical_application_url:
            from urllib.parse import urlsplit

            target = urlsplit(str(job.canonical_application_url))
            if (
                target.scheme == "https"
                and target.hostname not in {"hiringcafe.com", "www.hiringcafe.com"}
                and not job.application_url
            ):
                updates["application_url"] = job.canonical_application_url
        updates["canonical_application_url"] = None
    if not verified:
        updates["last_verified_at"] = None
    return job.model_copy(update=updates), verified


def sync_bundle(bundle: HandoffBundle, repository: JobRepository, report: SyncReport) -> None:
    runs: dict[str, HandoffRun] = {}
    conflicts = set()
    for run in bundle.runs:
        if report.source == "json":
            report.vacancy_rows += len(run.vacancies)
        if runs.setdefault(run.run_id, run) != run:
            conflicts.add(run.run_id)

    public_plan = {
        ("public", f"{family}/{scope}")
        for family in FAMILIES
        for scope in ("london-hybrid", "uk-remote")
    }
    if not runs:
        report.issues.append("No discovery run manifests found")
    unassigned_errors = bool(report.issues or conflicts)
    encountered = set()
    for run in sorted(runs.values(), key=lambda run: (run.run_timestamp, run.run_id)):
        if run.run_id in conflicts:
            report.issues.append("Conflicting discovery run manifests")
            continue
        report.runs.append(RunMetadata.model_validate(run.model_dump(exclude={"vacancies"})))
        label = f"Run {len(report.runs)}"
        start = len(report.issues)
        searches = {(entry.discovery_source, entry.query): entry for entry in run.coverage.searches}
        missing_public = sorted(query for _, query in public_plan - searches.keys())
        missing_account = sorted(
            {"saved_search", "saved_job", "talent_agent"} - {kind for kind, _ in searches}
        )
        if missing_public:
            report.issues.append(f"{label}: missing public family or location coverage")
        if missing_account:
            report.issues.append(f"{label}: missing account or Talent Agent coverage")
        if len(searches) != len(run.coverage.searches):
            report.issues.append(f"{label}: repeated search coverage")
        if any(item.status != "complete" for item in searches.values()):
            report.issues.append(f"{label}: incomplete discovery coverage")
        if run.coverage.verification_limitations:
            report.issues.append(f"{label}: verification limitations reported")
        if run.coverage.vacancy_count != len(run.vacancies):
            report.issues.append(f"{label}: manifest vacancy count mismatch")
        observed = {}
        for number, raw in enumerate(run.vacancies, start=1):
            try:
                observation = VacancyObservation.model_validate(raw)
                job, verified = verified_job(observation, run)
                repository.upsert(
                    job,
                    observation.query,
                    verified_fields=verified,
                    observed_at=run.run_timestamp,
                    assessment_run_id=run.run_id,
                )
            except (ValidationError, ValueError, LocalStateConflict):
                report.invalid_rows += 1
                report.issues.append(f"{label} vacancy {number}: invalid or conflicting record")
                continue
            search = searches.get((observation.discovery_source, observation.query))
            observed.setdefault((observation.discovery_source, observation.query), set()).add(
                job.hiringcafe_id
            )
            if search is None or search.status in {"unavailable", "not_run"} or search.matches == 0:
                issue = f"{label}: vacancy has inconsistent or missing search coverage"
                if issue not in report.issues:
                    report.issues.append(issue)
            encountered.add(job.hiringcafe_id)
            report.imported_rows += 1
        incomplete = [
            {"source": source, "query": query, "status": search.status}
            for (source, query), search in sorted(searches.items())
            if search.status != "complete"
        ]
        mismatches = [
            {"source": source, "query": query, "reported": search.matches, "observed": count}
            for (source, query), search in sorted(searches.items())
            if search.status == "complete"
            and search.matches != (count := len(observed.get((source, query), ())))
        ]
        if mismatches:
            report.issues.append(f"{label}: complete searches have unverified or mismatched counts")
        report.coverage_checks.append(
            {
                "run_id": run.run_id,
                "status": "complete" if len(report.issues) == start else "partial",
                "missing_public_keys": missing_public,
                "missing_account_sources": missing_account,
                "incomplete_searches": incomplete,
                "count_mismatches": mismatches,
                "attempted_public_keys": sorted(
                    query
                    for source, query in public_plan & searches.keys()
                    if searches[source, query].status != "not_run"
                ),
                "bounded_searches": [
                    {
                        "source": source,
                        "query": query,
                        "observed": len(observed.get((source, query), ())),
                    }
                    for (source, query), search in sorted(searches.items())
                    if search.result_scope == "bounded"
                ],
                "recovery_public_keys": sorted(
                    set(missing_public)
                    | {
                        item["query"]
                        for item in incomplete + mismatches
                        if item["source"] == "public"
                    }
                ),
            }
        )
    report.unique_vacancies = len(
        {job.hiringcafe_id for key in encountered if (job := repository.get(key)) is not None}
    )
    if report.issues:
        report.status = "partial"
    if report.runs and not unassigned_errors:
        latest = report.runs[-1].run_timestamp
        current_ids = {run.run_id for run in report.runs if run.run_timestamp == latest}
        if all(
            item["status"] == "complete"
            for item in report.coverage_checks
            if item["run_id"] in current_ids
        ):
            report.current_coverage_status = "complete"


def reconcile(
    repository: JobRepository,
    source: Literal["google_sheets", "json"],
    load: Callable[[SyncReport], HandoffBundle],
) -> SyncReport:
    report = SyncReport(source=source)
    try:
        sync_bundle(load(report), repository, report)
    except ProviderError as exc:
        report.status = "failed"
        report.current_coverage_status = "failed"
        report.issues.append(str(exc))
    with repository.connection as connection:
        connection.execute(
            "INSERT INTO sync_attempts (finished_at, report) VALUES (?, ?)",
            (datetime.now(UTC).isoformat(), report.model_dump_json()),
        )
    logger.info(
        "Vacancy sync %s with %d imported rows, %d unique vacancies and %d issues",
        report.status,
        report.imported_rows,
        report.unique_vacancies,
        len(report.issues),
    )
    return report


def last_sync(repository: JobRepository) -> dict | None:
    row = repository.connection.execute(
        "SELECT finished_at, report FROM sync_attempts ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {"finished_at": row[0], **json.loads(row[1])} if row else None
