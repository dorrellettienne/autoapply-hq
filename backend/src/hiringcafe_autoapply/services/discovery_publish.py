"""Build the existing v2 discovery handoff without granting Sheets write access."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from ..models.handoff import QUEUE_COLUMNS, HandoffRun, SearchCoverage, VacancyObservation
from ..models.job import Job
from ..storage.application_repository import QueueError
from .discovery import FAMILIES
from .orchestration import safe_write
from .sync import verified_job

REQUIRED = {
    ("public", f"{family}/{scope}")
    for family in FAMILIES
    for scope in ("london-hybrid", "uk-remote")
}
ACCOUNT = {
    "saved_search": "saved-searches",
    "saved_job": "saved-jobs",
    "talent_agent": "tech-transition",
}
FIELDS = set(Job.model_fields) - {
    "discovery_source",
    "processing_status",
    "manual_overrides",
    "requisition_verified",
}


def prepare(raw):
    """Validate actual observations and fill missing coverage as not_run, never complete."""
    if set(raw) - {"run_id", "run_timestamp", "searches", "observations", "limitations"}:
        raise QueueError("Unexpected discovery input fields")
    stamp = raw.get("run_timestamp") or datetime.now(UTC).isoformat()
    run = HandoffRun(
        run_id=raw["run_id"],
        run_timestamp=stamp,
        coverage={"vacancy_count": 0, "searches": [], "verification_limitations": []},
        vacancies=[],
    )
    coverage = {}
    limits = list(raw.get("limitations", []))
    for data in raw.get("searches", []):
        item = SearchCoverage.model_validate(data)
        key = (item.discovery_source, item.query)
        if key in coverage:
            raise QueueError("Consolidate repeated search coverage before publishing")
        coverage[key] = item
    observed = {}
    counts = {}
    for data in raw.get("observations", []):
        item = VacancyObservation.model_validate(data)
        if set(item.job) - FIELDS:
            raise QueueError("Unexpected vacancy fields; use canonical public metadata only")
        job, _ = verified_job(item, run)
        key = (item.discovery_source, item.query, job.hiringcafe_id)
        if key in observed and observed[key] != item:
            raise QueueError("Conflicting observations of the same vacancy and search")
        observed[key] = item
    for source, query, _ in observed:
        key = (source, query)
        counts[key] = counts.get(key, 0) + 1
    for key in sorted(REQUIRED | set(counts)):
        if key not in coverage:
            coverage[key] = SearchCoverage(
                discovery_source=key[0],
                query=key[1],
                status="partial" if key in counts else "not_run",
                matches=counts.get(key),
            )
    for source, query in ACCOUNT.items():
        if not any(key[0] == source for key in coverage):
            coverage[source, query] = SearchCoverage(
                discovery_source=source, query=query, status="not_run"
            )
    for key, item in list(coverage.items()):
        n = counts.get(key, 0)
        if n and (item.status in {"unavailable", "not_run"} or item.matches == 0):
            raise QueueError("Observation conflicts with declared search coverage")
        if item.status == "complete" and item.matches != n:
            limits.append(f"Unverified complete count: {key[0]}/{key[1]}")
            coverage[key] = item.model_copy(update={"status": "partial", "result_scope": "unknown"})
    run.vacancies = [item.model_dump(mode="json") for item in observed.values()]
    run.coverage.vacancy_count = len(run.vacancies)
    run.coverage.searches = list(coverage.values())
    run.coverage.verification_limitations = list(dict.fromkeys(limits))
    bundle = {"platform": "hiringcafe", "version": 2, "runs": [run.model_dump(mode="json")]}
    rows = []
    timestamp = run.run_timestamp.isoformat()
    for item in observed.values():
        payload = item.model_dump(mode="json", exclude={"discovery_source", "query"})
        cell = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(cell.encode("utf-16-le")) // 2 > 49000:
            raise QueueError("Vacancy exceeds Sheets cell capacity; use full JSON handoff")
        rows.append(
            [
                2,
                run.run_id,
                timestamp,
                "vacancy",
                item.discovery_source,
                item.query,
                item.job["hiringcafe_id"],
                cell,
                "",
            ]
        )
    rows.append(
        [
            2,
            run.run_id,
            timestamp,
            "run",
            "",
            "",
            "",
            "",
            json.dumps(
                run.coverage.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
            ),
        ]
    )
    return bundle, {
        "run_id": run.run_id,
        "rows": rows,
        "headers": list(QUEUE_COLUMNS),
        "observation_count": len(observed),
        "distinct_vacancy_count": len({key[2] for key in observed}),
        "status": "prepared_not_published",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise QueueError("Choose a new run-specific output directory")
    bundle, plan = prepare(json.loads(args.input.read_text(encoding="utf-8-sig")))
    args.output.mkdir(parents=True, exist_ok=False)
    safe_write(args.output / "handoff.json", bundle)
    safe_write(args.output / "rows.json", plan)
    print(json.dumps({key: value for key, value in plan.items() if key != "rows"}))


if __name__ == "__main__":
    main()
