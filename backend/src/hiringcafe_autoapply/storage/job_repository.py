import json
from collections.abc import Callable
from datetime import UTC, datetime
from sqlite3 import Connection
from urllib.parse import urlsplit, urlunsplit

from ..models.job import Job


class LocalStateConflict(Exception):
    """Duplicate records carry incompatible local decisions."""


def identity_keys(job: Job) -> list[tuple[str, str]]:
    keys = [("hiringcafe", job.hiringcafe_id)]
    if job.employer and job.employer_requisition_id and job.requisition_verified:
        value = json.dumps([" ".join(job.employer.casefold().split()), job.employer_requisition_id])
        keys.append(("requisition", value))
    if job.canonical_application_url:
        url = urlsplit(str(job.canonical_application_url))
        keys.append(("application", urlunsplit(url._replace(fragment=""))))
    return keys


def merge_records(previous: Job, incoming: Job) -> Job:
    combined = previous.model_dump()
    current = incoming.model_dump(exclude_none=True, exclude_unset=True)
    for field in ("hiringcafe_id", "discovered_at", "discovery_source"):
        current.pop(field, None)
    if previous.requisition_verified and not incoming.requisition_verified:
        for field in ("employer_requisition_id", "requisition_verified"):
            current.pop(field, None)
    if incoming.availability == "unknown" or (
        previous.availability == "closed"
        and incoming.availability == "open"
        and (
            incoming.last_verified_at is None
            or (
                previous.last_verified_at is not None
                and incoming.last_verified_at <= previous.last_verified_at
            )
        )
    ):
        current.pop("availability", None)
    if previous.last_verified_at and (
        incoming.last_verified_at is None or incoming.last_verified_at < previous.last_verified_at
    ):
        current = {
            field: value
            for field, value in current.items()
            if combined[field] is None or field == "processing_status"
        }
    return Job.model_validate(
        combined | current | {"discovered_at": min(previous.discovered_at, incoming.discovered_at)}
    )


def merge_sync_records(previous: Job, incoming: Job, verified_fields: set[str]) -> Job:
    existing = previous.model_dump()
    newer = incoming.last_verified_at is not None and (
        previous.last_verified_at is None or incoming.last_verified_at > previous.last_verified_at
    )
    protected = {
        "hiringcafe_id",
        "discovery_source",
        "discovered_at",
        "processing_status",
        "last_verified_at",
        "manual_overrides",
        "requisition_verified",
        *previous.manual_overrides,
    }
    changes = {
        field: value
        for field, value in incoming.model_dump(exclude_none=True, exclude_unset=True).items()
        if field not in protected
        and (
            existing[field] is None
            or (
                (newer or field == "availability" and previous.availability == "unknown")
                and field in verified_fields
            )
        )
    }
    if (
        "canonical_application_url" in changes
        and "application_url" not in protected
        and (newer or previous.application_url is None)
    ):
        changes["application_url"] = changes["canonical_application_url"]
    if newer and verified_fields:
        changes["last_verified_at"] = incoming.last_verified_at
    combined = existing | changes
    if (
        incoming.requisition_verified
        and combined["employer_requisition_id"] == incoming.employer_requisition_id
        and combined["employer"] == incoming.employer
        and "requisition_verified" not in previous.manual_overrides
    ):
        combined["requisition_verified"] = True
    combined["discovered_at"] = min(previous.discovered_at, incoming.discovered_at)
    return Job.model_validate(combined)


def merge_local_duplicates(previous: Job, duplicate: Job) -> Job:
    overrides = previous.manual_overrides | duplicate.manual_overrides
    decisions = {"suitability_score", "skills_gaps", *overrides}
    if previous.processing_status != "discovered" and duplicate.processing_status != "discovered":
        decisions.add("processing_status")
    for field in decisions:
        first = getattr(previous, field, None)
        second = getattr(duplicate, field, None)
        if (
            field in previous.manual_overrides
            and field in duplicate.manual_overrides
            and previous.manual_overrides[field] != duplicate.manual_overrides[field]
        ) or (first is not None and second is not None and first != second):
            raise LocalStateConflict("Duplicate vacancy has conflicting local decisions")
    merged = merge_sync_records(previous, duplicate, set())
    updates = {
        field: getattr(duplicate, field)
        for field in duplicate.manual_overrides
        if field in Job.model_fields and field not in previous.manual_overrides
    }
    updates["manual_overrides"] = overrides
    if previous.processing_status == "discovered":
        updates["processing_status"] = duplicate.processing_status
    if (
        duplicate.availability == "closed"
        and (
            previous.last_verified_at is None
            or (
                duplicate.last_verified_at is not None
                and duplicate.last_verified_at >= previous.last_verified_at
            )
        )
        and "availability" not in overrides
    ):
        updates["availability"] = "closed"
        updates["last_verified_at"] = duplicate.last_verified_at
    return Job.model_validate(merged.model_dump() | updates)


class JobRepository:
    def __init__(self, connection: Connection):
        self.connection = connection

    def upsert(
        self,
        job: Job,
        query: str,
        classify: Callable[[Job], Job] | None = None,
        *,
        verified_fields: set[str] | None = None,
        observed_at: datetime | None = None,
        assessment_run_id: str | None = None,
    ) -> Job:
        keys = identity_keys(job)
        with self.connection as connection:
            connection.execute("BEGIN IMMEDIATE")
            matches = sorted(
                {
                    row[0]
                    for key in keys
                    for row in connection.execute(
                        "SELECT vacancy_id FROM vacancy_keys WHERE kind = ? AND value = ?", key
                    )
                }
            )
            if matches:
                vacancy_id, *duplicates = matches
                record = self._load(vacancy_id)
                for duplicate in duplicates:
                    duplicate_record = self._load(duplicate)
                    if verified_fields is None:
                        record = merge_records(record, duplicate_record)
                    else:
                        record = merge_local_duplicates(record, duplicate_record)
                    connection.execute(
                        "UPDATE vacancy_keys SET vacancy_id = ? WHERE vacancy_id = ?",
                        (vacancy_id, duplicate),
                    )
                    connection.execute(
                        "UPDATE discoveries SET vacancy_id = ? WHERE vacancy_id = ?",
                        (vacancy_id, duplicate),
                    )
                    connection.execute("DELETE FROM vacancies WHERE id = ?", (duplicate,))
                record = (
                    merge_records(record, job)
                    if verified_fields is None
                    else merge_sync_records(record, job, verified_fields)
                )
            else:
                vacancy_id = connection.execute(
                    "INSERT INTO vacancies(record) VALUES (?)", (job.model_dump_json(),)
                ).lastrowid
                record = job
            if classify is not None:
                record = classify(record)
            connection.execute(
                "UPDATE vacancies SET record = ? WHERE id = ?",
                (record.model_dump_json(), vacancy_id),
            )
            connection.executemany(
                "INSERT OR IGNORE INTO vacancy_keys VALUES (?, ?, ?)",
                [(kind, value, vacancy_id) for kind, value in keys],
            )
            timestamp = (
                (observed_at or job.discovered_at)
                .astimezone(UTC)
                .isoformat(timespec="microseconds")
            )
            connection.execute(
                """
                INSERT INTO discoveries VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (vacancy_id, hiringcafe_id, source, query) DO UPDATE SET
                    first_seen = min(first_seen, excluded.first_seen),
                    last_seen = max(last_seen, excluded.last_seen)
                """,
                (vacancy_id, job.hiringcafe_id, job.discovery_source, query, timestamp, timestamp),
            )
            if assessment_run_id and (
                job.suitability_score is not None or job.skills_gaps is not None
            ):
                assessment = json.dumps(
                    {
                        "score": job.suitability_score,
                        "skills_gaps": job.skills_gaps,
                    },
                    sort_keys=True,
                )
                connection.execute(
                    "INSERT OR IGNORE INTO published_assessments VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        job.hiringcafe_id,
                        assessment_run_id,
                        timestamp,
                        job.discovery_source,
                        query,
                        assessment,
                    ),
                )
        return record

    def _load(self, vacancy_id: int) -> Job:
        row = self.connection.execute(
            "SELECT record FROM vacancies WHERE id = ?", (vacancy_id,)
        ).fetchone()
        return Job.model_validate_json(row[0])

    def get(self, job_id: str) -> Job | None:
        row = self.connection.execute(
            "SELECT vacancy_id FROM vacancy_keys WHERE kind = 'hiringcafe' AND value = ?",
            (job_id,),
        ).fetchone()
        return self._load(row[0]) if row else None

    def list_jobs(self) -> list[Job]:
        return [
            Job.model_validate_json(record)
            for (record,) in self.connection.execute("SELECT record FROM vacancies ORDER BY id")
        ]

    def export(self) -> list[dict]:
        rows = self.connection.execute("""
            SELECT v.record, d.hiringcafe_id, d.source, d.query, d.first_seen, d.last_seen
            FROM vacancies v JOIN discoveries d ON d.vacancy_id = v.id
            ORDER BY v.id, d.hiringcafe_id, d.source, d.query
        """)
        records = {}
        for payload, hiringcafe_id, source, query, first_seen, last_seen in rows:
            record = records.get(payload)
            if record is None:
                record = json.loads(payload) | {"discoveries": []}
                records[payload] = record
            record["discoveries"].append(
                {
                    "hiringcafe_id": hiringcafe_id,
                    "source": source,
                    "query": query,
                    "first_seen": first_seen,
                    "last_seen": last_seen,
                }
            )
        return list(records.values())
