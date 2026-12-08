"""Local, metadata-only intake for the separate hosted Gmail monitor."""

import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, Field, ValidationError, model_validator

from ..integrations.google_bridge import DOC, connect_bridge
from ..integrations.hiringcafe import ProviderError
from ..models.application import Contract, fingerprint
from ..storage.application_repository import APPLICATION_SCHEMA, ApplicationRepository, QueueError
from ..storage.database import open_database
from .application_catalog import VacancyCatalog
from .application_history import GmailHistory, effective_history, evidence_rows, import_evidence


class RecruitmentWindow(GmailHistory):
    window_start: AwareDatetime
    window_end: AwareDatetime

    @model_validator(mode="after")
    def bounded_window(self):
        if self.window_start >= self.window_end:
            raise ValueError("Recruitment windows must have positive duration")
        if any(not self.window_start <= row.message_at < self.window_end for row in self.records):
            raise ValueError("Message timestamp falls outside the recruitment window")
        return self


class RecruitmentInbox(Contract):
    version: Literal[1]
    windows: list[RecruitmentWindow] = Field(max_length=32)


INBOX_KEY = fingerprint("recruitment-inbox-v1")
INBOX_TITLE = "HiringCafe Private Recruitment Inbox"


def hosted_inbox(repo, settings, client):
    reserved = repo.db.execute(
        "SELECT file_id FROM bridge_operations WHERE operation_key=?", (INBOX_KEY,)
    ).fetchone()
    if reserved != (settings.recruitment_inbox_document_id,):
        raise QueueError("Recruitment inbox is not the bridge-owned reservation")
    file_id = reserved[0]
    if client.private(file_id, DOC, in_folder=True).get("name") != INBOX_TITLE:
        raise QueueError("Recruitment inbox identity changed")
    text = client.text(file_id)
    if not text.strip():
        return []
    from .candidate import reject_duplicate_keys

    inbox = RecruitmentInbox.model_validate(
        json.loads(text, object_pairs_hook=reject_duplicate_keys)
    )
    return [import_window(repo, window) for window in inbox.windows]


def import_window(repo, bundle):
    stamp = datetime.now(UTC)
    if bundle.window_end > stamp:
        raise QueueError("Recruitment window ends in the future")
    payload = bundle.model_dump(mode="json")
    payload["records"].sort(key=lambda item: item["locator"])
    receipt = fingerprint(payload)
    window = {
        "window_start": bundle.window_start.astimezone(UTC).isoformat(),
        "window_end": bundle.window_end.astimezone(UTC).isoformat(),
    }
    prior = repo.db.execute(
        "SELECT counts FROM recruitment_windows WHERE fingerprint=?", (receipt,)
    ).fetchone()
    if prior:
        return {
            "status": "review" if json.loads(prior[0])["conflicts"] else "replay",
            "coverage": bundle.coverage,
            **window,
        }
    source = "gmail:unavailable" if bundle.coverage == "unavailable" else "gmail"
    counts = import_evidence(repo, source, bundle.records, coverage=bundle.coverage, immutable=True)
    counts["event_types"] = dict(Counter(item.status for item in bundle.records))
    with repo.db as db:
        db.execute(
            "INSERT OR IGNORE INTO recruitment_windows VALUES (?,?,?,?,?,?)",
            (
                receipt,
                bundle.window_start.astimezone(UTC).isoformat(),
                bundle.window_end.astimezone(UTC).isoformat(),
                bundle.coverage,
                stamp.isoformat(),
                json.dumps(counts),
            ),
        )
    return {
        "status": "review" if counts["conflicts"] else "imported",
        "coverage": bundle.coverage,
        **window,
        **counts,
    }


def poll_inbox(repo, directory):
    from .orchestration import read_json

    results = []
    for entry in sorted(directory.glob("*.json")):
        try:
            if entry.is_symlink() or not entry.is_file():
                raise ValueError("Recruitment inbox entry must be a local file")
            result = import_window(repo, RecruitmentWindow.model_validate(read_json(entry)))
        except (OSError, ValueError, ValidationError, QueueError) as exc:
            result = {"status": "rejected", "reason": type(exc).__name__}
        results.append(result)
    return results


def poll_recruitment(repo, settings, directory):
    results = poll_inbox(repo, directory / "recruitment-inbox")
    if settings.recruitment_inbox_document_id:
        try:
            with connect_bridge(settings) as client:
                results.extend(hosted_inbox(repo, settings, client))
        except (OSError, ValueError, ValidationError, QueueError, ProviderError) as exc:
            results.append({"status": "rejected", "reason": type(exc).__name__})
    return results


def coverage_needs_attention(results):
    if any(row["status"] in {"review", "rejected"} for row in results):
        return True
    targeted = sorted(
        (datetime.fromisoformat(row["window_start"]), datetime.fromisoformat(row["window_end"]))
        for row in results
        if row.get("coverage") == "targeted" and row.get("window_start") and row.get("window_end")
    )
    for row in results:
        if row.get("coverage") == "targeted":
            continue
        if not row.get("window_start") or not row.get("window_end"):
            return True
        through = datetime.fromisoformat(row["window_start"])
        end = datetime.fromisoformat(row["window_end"])
        for start, stop in targeted:
            if start <= through:
                through = max(through, stop)
        if through < end:
            return True
    return False


def monitor_status(repo, vacancies):
    windows = repo.db.execute(
        "SELECT window_start,window_end,coverage,counts FROM recruitment_windows "
        "ORDER BY window_start,window_end"
    ).fetchall()
    through = None
    for start, end, coverage, counts in windows:
        if coverage != "targeted" or json.loads(counts)["conflicts"]:
            continue
        if through is None or start <= through:
            through = max(end, through) if through else end
    by_message = {}
    for app in repo.list_applications():
        try:
            job, _ = vacancies.resolve(app.hiringcafe_id)
        except QueueError:
            continue
        for item in effective_history(repo, app, job)["evidence"]:
            if item["source"] == "gmail":
                by_message.setdefault(item["locator"], []).append(
                    {
                        "application_id": app.id,
                        "event": item["status"],
                        "confidence": item["confidence"],
                        "conflict": item["conflict"],
                    }
                )
    return {
        "window_counts": dict(Counter(row[2] for row in windows)),
        "targeted_contiguous_through": through,
        "events": [
            {
                "message_id": key,
                "matches": matches,
                "review_required": len(matches) != 1
                or matches[0]["confidence"] != "exact"
                or matches[0]["conflict"],
            }
            for key, matches in sorted(by_message.items())
        ],
        "unmatched_events": [
            {"message_id": item["locator"], "event": item["status"]}
            for source, _, raw, _ in evidence_rows(repo)
            if source == "gmail" and (item := json.loads(raw))["locator"] not in by_message
        ],
    }


def watchlist(repo, vacancies):
    roles = []
    for app in repo.list_applications():
        try:
            job, _ = vacancies.resolve(app.hiringcafe_id)
        except QueueError:
            continue
        if job.employer and job.title:
            roles.append(
                {
                    "application_id": app.id,
                    "employer": job.employer,
                    "role": job.title,
                    "hiringcafe_id": job.hiringcafe_id,
                    "verified_requisition": (
                        job.employer_requisition_id if job.requisition_verified else None
                    ),
                }
            )
    return roles


def run(args, settings, emit):
    from sqlite3 import connect

    from .orchestration import runner_lock

    if args.command == "recruitment-schema":
        emit(
            {
                "window": RecruitmentWindow.model_json_schema(),
                "hosted_inbox": RecruitmentInbox.model_json_schema(),
            }
        )
        return 0
    paths = {
        settings.application_database_path.resolve(),
        settings.database_path.resolve(),
        settings.candidate_database_path.resolve(),
    }
    if len(paths) != 3:
        raise QueueError("Recruitment requires distinct local databases")
    with (
        runner_lock(settings.orchestration_directory),
        closing(open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)) as db,
    ):
        repo = ApplicationRepository(db)
        if args.command == "recruitment-setup":
            from .bridge import ensure_document

            with connect_bridge(settings) as client:
                client.check()
                identifier = ensure_document(repo, client, INBOX_KEY, INBOX_TITLE)
                emit({"document_id": identifier})
            return 0
        if args.command == "recruitment-import":
            result = poll_recruitment(repo, settings, settings.orchestration_directory)
            emit(result)
            return 2 if coverage_needs_attention(result) else 0
        uri = settings.database_path.resolve().as_uri() + "?mode=ro"
        with closing(connect(uri, uri=True)) as data:
            catalog = VacancyCatalog(data)
            emit(
                watchlist(repo, catalog)
                if args.command == "recruitment-watchlist"
                else monitor_status(repo, catalog)
            )
    return 0
