"""Read-only projections from discovery and candidate data."""

import json
from datetime import UTC, date, datetime, time, timedelta
from sqlite3 import Connection

from ..models.application import Assessment, fingerprint
from ..models.job import Job
from ..storage.application_repository import QueueError
from ..storage.candidate_repository import CandidateRepository
from ..storage.job_repository import JobRepository, identity_keys


class VacancyCatalog:
    def __init__(self, connection: Connection):
        self.db = connection
        self.jobs = JobRepository(connection)
        self.has_assessments = bool(
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'published_assessments'"
            ).fetchone()
        )

    def resolve(self, hiringcafe_id: str) -> tuple[Job, list[tuple[str, str]]]:
        job = self.jobs.get(hiringcafe_id)
        if job is None:
            raise QueueError("HiringCafe vacancy was not found")
        keys = self.db.execute(
            """
            SELECT kind, value FROM vacancy_keys WHERE vacancy_id = (
                SELECT vacancy_id FROM vacancy_keys WHERE kind = 'hiringcafe' AND value = ?
            )
        """,
            (hiringcafe_id,),
        ).fetchall()
        return job, sorted(set(keys) | set(identity_keys(job)))

    def assessment(self, job: Job, *, now: datetime, max_age: timedelta) -> Assessment:
        rows = (
            self.db.execute(
                """
            SELECT a.hiringcafe_id, run_id, observed_at, source, query, assessment
            FROM published_assessments a
            JOIN vacancy_keys k ON k.kind = 'hiringcafe' AND k.value = a.hiringcafe_id
            WHERE k.vacancy_id = (
                SELECT vacancy_id FROM vacancy_keys WHERE kind = 'hiringcafe' AND value = ?
            )
            ORDER BY observed_at DESC, run_id, source, query, a.hiringcafe_id, assessment
        """,
                (job.hiringcafe_id,),
            ).fetchall()
            if self.has_assessments
            else []
        )
        if not rows:
            return Assessment(
                score=job.suitability_score,
                skills_gaps=job.skills_gaps,
                reason="missing" if job.suitability_score is None else "undated",
            )
        observations = [
            {
                "hiringcafe_id": identifier,
                "run_id": run,
                "observed_at": stamp,
                "source": source,
                "query": query,
                **json.loads(payload),
            }
            for identifier, run, stamp, source, query, payload in rows
        ]
        latest = [item for item in observations if item["observed_at"] == rows[0][2]]
        scores = {item["score"] for item in latest if item["score"] is not None}
        gaps = {
            tuple(sorted(set(item["skills_gaps"])))
            for item in latest
            if item["skills_gaps"] is not None
        }
        if len(scores) > 1 or len(gaps) > 1:
            return Assessment(reason="conflicting", observations=observations)
        score = next(iter(scores), None)
        stamp = datetime.fromisoformat(rows[0][2])
        reason = "missing" if score is None else "current"
        if score is not None and (stamp > now or now - stamp > max_age):
            reason = "stale"
        return Assessment(
            score=score,
            skills_gaps=list(next(iter(gaps))) if gaps else None,
            reason=reason,
            observations=observations,
        )


class CandidateCatalog:
    def __init__(self, repository: CandidateRepository | None):
        self.entries = repository.entries() if repository else {}
        self.fingerprint = (
            fingerprint(
                [[key, revision, approved] for key, (_, revision, approved) in self.entries.items()]
            )
            if self.entries
            else None
        )
        floors = [
            r.minimum_annual_gbp
            for r, _, _ in self.entries.values()
            if r.kind == "preferences"
            and r.verification in {"verified", "self_reported"}
            and r.minimum_annual_gbp is not None
        ]
        self.salary_floor = max(floors, default=29_000)

    def evidence(self, identifiers: list[str]) -> list[dict]:
        result = []
        for identifier in sorted(identifiers):
            if identifier not in self.entries:
                raise QueueError("A selected candidate evidence ID was not found")
            record = self.entries[identifier][0]
            if record.verification not in {"verified", "self_reported"}:
                raise QueueError(
                    "Inferred or unknown candidate records cannot be exported as evidence"
                )
            result.append(
                {
                    "id": identifier,
                    "verification": record.verification,
                    "record": record.model_dump(mode="json"),
                }
            )
        return result


def recency(job: Job) -> float:
    posted = job.posted_at
    if isinstance(posted, datetime):
        return posted.timestamp()
    if isinstance(posted, date):
        return datetime.combine(posted, time.min, tzinfo=UTC).timestamp()
    return float("-inf")


def salary_priority(job: Job, floor: int) -> int:
    minimum = job.salary_minimum if job.salary_minimum is not None else job.salary_maximum
    if (
        minimum is None
        or (job.currency or "").upper() != "GBP"
        or job.salary_frequency not in {"year", "yearly", "annual", "annually", "per year"}
    ):
        return 1
    return 2 if minimum >= floor else 0
