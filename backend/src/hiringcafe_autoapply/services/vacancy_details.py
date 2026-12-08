"""Enrich existing HiringCafe vacancies without altering discovery coverage or assessment."""

from datetime import UTC, datetime

from ..models.job import Job
from ..storage.application_repository import QueueError
from ..storage.job_repository import JobRepository
from .freshness import rank as freshness_rank
from .vacancy_content import description_has_role_content


def backlog(repo: JobRepository, *, timestamp=None) -> list[dict]:
    timestamp = timestamp or datetime.now(UTC)
    result = []
    ranks = {}
    attempted = dict(
        repo.connection.execute("SELECT hiringcafe_id, attempted_at FROM vacancy_detail_attempts")
    )
    for job in repo.list_jobs():
        if job.availability == "closed":
            continue
        missing = [
            field
            for field in ("description", "hiringcafe_url")
            if not str(getattr(job, field) or "").strip()
        ]
        if not description_has_role_content(job.description) and "description" not in missing:
            missing.append("description")
        if missing:
            ranks[job.hiringcafe_id] = freshness_rank(job, timestamp)
            result.append(
                {
                    "hiringcafe_id": job.hiringcafe_id,
                    "employer": job.employer,
                    "title": job.title,
                    "missing": missing,
                    "suitability_score": job.suitability_score,
                }
            )
    return sorted(
        result,
        key=lambda row: (
            ranks[row["hiringcafe_id"]],
            attempted.get(row["hiringcafe_id"], ""),
            -(row["suitability_score"] or 0),
            row["hiringcafe_id"],
        ),
    )


def record_attempt(repo: JobRepository, key: str, outcome: str) -> None:
    if repo.get(key) is None:
        raise QueueError("Detail attempt must refer to an existing vacancy")
    if outcome not in {"enriched", "unavailable", "rejected"}:
        raise QueueError("Unknown detail attempt outcome")
    with repo.connection as db:
        db.execute(
            "INSERT INTO vacancy_detail_attempts VALUES (?,?,?) "
            "ON CONFLICT(hiringcafe_id) DO UPDATE SET attempted_at=excluded.attempted_at,"
            "outcome=excluded.outcome",
            (key, datetime.now(UTC).isoformat(), outcome),
        )


def import_detail(repo: JobRepository, data: dict) -> Job:
    """Accept public details for a known exact vacancy ID, not a search summary."""
    key = data.get("id")
    if not isinstance(key, str):
        raise QueueError("HiringCafe detail ID is missing")
    previous = repo.get(key)
    if previous is None:
        raise QueueError("Detail must match an already discovered vacancy")
    for name, field in (("company", "employer"), ("title", "title")):
        value = data.get(name)
        if (
            not isinstance(value, str)
            or not value.strip()
            or (
                getattr(previous, field)
                and value.strip().casefold() != getattr(previous, field).strip().casefold()
            )
        ):
            raise QueueError("Detail employer or title does not match the stored vacancy")
    description = data.get("description")
    if not description_has_role_content(description):
        raise QueueError("Full HiringCafe description unavailable")
    stamp = datetime.now(UTC)
    fields = {
        "hiringcafe_id": key,
        "employer": data["company"],
        "title": data["title"],
        "description": description,
        "discovery_source": "detail",
        "last_verified_at": stamp,
        "discovered_at": stamp,
    }
    # The connector returns the public HiringCafe job-page URL as applyUrl.
    if data.get("applyUrl"):
        fields["hiringcafe_url"] = data["applyUrl"]
    verified = set(fields) & {"description", "employer", "title", "hiringcafe_url"}
    incoming = Job.model_validate(fields)
    return repo.upsert(incoming, key, verified_fields=verified, observed_at=stamp)
