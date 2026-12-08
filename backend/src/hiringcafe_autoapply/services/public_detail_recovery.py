"""Bounded public MCP enrichment using the existing vacancy importer."""

from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from ..integrations.hiringcafe import ProviderError
from ..integrations.hiringcafe_mcp import detail
from ..storage.application_repository import QueueError
from .hq_scope import employer_allowed
from .orchestration import read_json, runner_lock, safe_write
from .vacancy_content import description_has_role_content
from .vacancy_details import backlog, import_detail, record_attempt


def recover(repo, directory, *, limit=8, fetch=detail, timestamp=None, selected_ids=()):
    if not 1 <= limit <= 8:
        raise ValueError("Public detail batch must contain one to eight vacancies")
    stamp = timestamp or datetime.now(UTC)
    folder = directory / "public-detail-recovery"
    receipt = folder / "latest.json"
    with runner_lock(folder):
        if receipt.exists():
            previous = read_json(receipt)
            next_due = datetime.fromisoformat(previous["next_due"])
            if stamp < next_due:
                return {
                    "status": "not_due",
                    "next_due": previous["next_due"],
                    "previous_status": previous["status"],
                }
        rows = [
            row for row in backlog(repo, timestamp=stamp) if employer_allowed(row.get("employer"))
        ]
        rows.sort(key=lambda row: row["hiringcafe_id"] not in selected_ids)
        result = {
            "status": "running",
            "started_at": stamp.isoformat(),
            "next_due": (stamp + timedelta(hours=1)).isoformat(),
            "backlog_before": len(rows),
            "attempted": 0,
            "outcomes": [],
        }
        # Persist the reservation before network calls: an interrupted batch
        # must not repeat its budget on every five-minute runner cycle.
        safe_write(receipt, result)
        for row in rows[:limit]:
            key = row["hiringcafe_id"]
            current = repo.get(key)
            if current is None or current.availability == "closed":
                continue
            if description_has_role_content(current.description) and current.hiringcafe_url:
                continue
            result["attempted"] += 1
            safe_write(receipt, result)
            try:
                job = fetch(key)
                if job.get("id") != key:
                    raise QueueError("Public detail returned a different vacancy")
                # Reject any unexpected collision instead of merging distinct identities.
                from ..models.job import Job
                from ..storage.job_repository import identity_keys

                incoming = Job(
                    hiringcafe_id=key,
                    hiringcafe_url=job["applyUrl"],
                    discovery_source="detail",
                )
                matches = {
                    item[0]
                    for kind, value in identity_keys(incoming)
                    for item in repo.connection.execute(
                        "SELECT vacancy_id FROM vacancy_keys WHERE kind=? AND value=?",
                        (kind, value),
                    )
                }
                if len(matches) != 1:
                    raise QueueError("Public detail has ambiguous local identity")
                import_detail(repo, job)
                record_attempt(repo, key, "enriched")
                outcome = {"hiringcafe_id": key, "status": "enriched"}
            except ProviderError as exc:
                record_attempt(repo, key, "unavailable")
                result["outcomes"].append(
                    {"hiringcafe_id": key, "status": "unavailable", "reason": str(exc)}
                )
                # No automatic HTTP retries; a provider failure stops this batch.
                result["status"] = "provider_blocked"
                if "rate limit" in str(exc):
                    # Conservative 24-hour cooldown when the limit is unknown.
                    result["next_due"] = (stamp + timedelta(hours=24)).isoformat()
                break
            except (QueueError, ValidationError, KeyError, AttributeError, TypeError):
                record_attempt(repo, key, "rejected")
                outcome = {"hiringcafe_id": key, "status": "rejected"}
            result["outcomes"].append(outcome)
            safe_write(receipt, result)
        if result["status"] == "running":
            result["status"] = "completed"
        result["backlog_after"] = len(backlog(repo, timestamp=stamp))
        result["enriched"] = sum(x["status"] == "enriched" for x in result["outcomes"])
        result["finished_at"] = datetime.now(UTC).isoformat()
        safe_write(receipt, result)
        return result
