import argparse
import json
import logging
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from sqlite3 import Error as DatabaseError
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from .config import Settings, configure_logging
from .integrations.google_docs import read_master_cv
from .integrations.google_sheets import read_queue
from .integrations.hiringcafe import JsonHiringCafeProvider, ProviderError, request
from .models.job import parse_vacancy
from .models.search import DiscoveryReport
from .services.application_cli import COMMANDS, register_application_commands, run_application
from .services.bridge_cli import register as register_bridge
from .services.bridge_cli import run as run_bridge
from .services.candidate import CANDIDATE_COMMANDS, register_candidate_commands, run_candidate
from .services.discovery import collect, discover
from .services.master_cv import refresh_cv
from .services.operations import check_operations
from .services.orchestration import run as run_orchestration
from .services.recruitment import run as run_recruitment
from .services.sync import check_headers, last_sync, queue_bundle, read_handoff, reconcile
from .services.vacancy_details import backlog, import_detail, record_attempt
from .storage.application_repository import QueueError
from .storage.database import open_database
from .storage.job_repository import JobRepository

logger = logging.getLogger(__name__)


def emit(value: object) -> None:
    def encode(model: BaseModel):
        return model.model_dump(mode="json")

    print(json.dumps(value, default=encode, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import and inspect vacancy and candidate data")
    parser.add_argument("--input", type=Path, help="Local JSON input bundle")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Check provider and live connection status")
    commands.add_parser("saved-searches", help="List saved searches supplied in a bundle")
    commands.add_parser("saved-jobs", help="List saved jobs supplied in a bundle")
    commands.add_parser("discover", help="Import and classify vacancies")
    detail = commands.add_parser("job", help="Show one vacancy, including its description")
    detail.add_argument("job_id")
    listing = commands.add_parser("list", help="List locally stored vacancies")
    listing.add_argument("--status", choices=("priority", "secondary", "excluded", "discovered"))
    commands.add_parser("export", help="Export local vacancies with provenance as JSON")
    detail_backlog = commands.add_parser(
        "vacancy-detail-backlog", help="List incomplete active vacancy records"
    )
    detail_backlog.add_argument("--limit", type=int, choices=range(1, 101))

    commands.add_parser(
        "vacancy-detail-import", help="Import verified details for existing vacancies"
    )
    connection_check = commands.add_parser(
        "check-google-connection", help="Read and validate the Google Queue header"
    )
    connection_check.add_argument(
        "--authorize", action="store_true", help="Run the Google OAuth desktop consent flow"
    )
    commands.add_parser("sync-jobs", help="Import the Google Queue or a version 2 JSON handoff")
    commands.add_parser("sync-status", help="Show the latest local queue synchronisation attempt")
    docs_check = commands.add_parser(
        "check-google-docs-connection", help="Verify read-only access to the master CV"
    )
    docs_check.add_argument(
        "--authorize", action="store_true", help="Start Docs-only desktop consent"
    )
    commands.add_parser(
        "candidate-cv-propose", help="Refresh the private master CV review proposal"
    )
    register_candidate_commands(commands)
    register_application_commands(commands)
    register_bridge(commands)
    runner = commands.add_parser(
        "orchestration-run", help="Coordinate one or more preparation cycles"
    )
    runner.add_argument("--watch", action="store_true")
    runner.add_argument("--read-response-tab", action="store_true")
    runner.add_argument("--bridge-worker", help="Opt into the dedicated file-scoped bridge")
    runner.add_argument(
        "--bridge-receive-only",
        action="store_true",
        help="Read bridge responses without publishing pending requests",
    )
    runner.add_argument("--refresh-quality", action="store_true")
    runner.add_argument("--browser-budget", type=int, choices=range(9), default=2)
    runner.add_argument("--evidence", action="append", default=[])
    commands.add_parser("orchestration-schema", help="Print proposed channel headers and schemas")
    commands.add_parser("orchestration-health", help="Read the latest orchestration health report")
    commands.add_parser("orchestration-review", help="Read the latest candidate review queue")
    commands.add_parser("orchestration-stop", help="Ask a polling runner to stop after its cycle")
    commands.add_parser("recruitment-schema", help="Print the private Gmail monitoring schema")
    commands.add_parser("recruitment-setup", help="Reserve the private hosted Gmail handoff Doc")
    commands.add_parser("recruitment-import", help="Import staged recruitment email metadata")
    commands.add_parser("recruitment-status", help="Review recruitment events and mailbox coverage")
    commands.add_parser("recruitment-watchlist", help="Export employer and role search targets")
    operations = commands.add_parser("operations-check", help="Verify local deployment safeguards")
    operations.add_argument("--restore-drill", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = Settings()
        configure_logging(settings)
        if args.command.startswith("bridge-"):
            return run_bridge(args, settings, emit)
        if args.command.startswith("orchestration-"):
            return run_orchestration(settings, args, emit)
        if args.command.startswith("recruitment-"):
            return run_recruitment(args, settings, emit)
        if args.command == "operations-check":
            report = check_operations(settings, restore_drill=args.restore_drill)
            emit(report)
            return 0 if report["status"] == "verified" else 2
        if args.command in CANDIDATE_COMMANDS:
            return run_candidate(args, settings, emit)
        if args.command in COMMANDS:
            return run_application(args, settings, emit)
        if args.command == "check-google-docs-connection":
            read_master_cv(settings, authorize=args.authorize)
            emit({"status": "connected", "scope": "documents.readonly", "resource": "master_cv"})
            return 0
        if args.command == "candidate-cv-propose":
            emit(refresh_cv(settings))
            return 0
        if args.command == "check-google-connection":
            check_headers(read_queue(settings, authorize=args.authorize, header_only=True))
            emit({"status": "connected", "tab": "HiringCafe Queue", "schema_version": 2})
            return 0
        if args.command in {"sync-jobs", "sync-status"}:
            with closing(open_database(settings.database_path)) as connection:
                repository = JobRepository(connection)
                if args.command == "sync-status":
                    emit(last_sync(repository) or {"status": "never_synced"})
                    return 0
                if args.input:
                    report = reconcile(repository, "json", lambda _: read_handoff(args.input))
                else:
                    report = reconcile(
                        repository,
                        "google_sheets",
                        lambda report: queue_bundle(read_queue(settings), report),
                    )
                emit(report)
                return {"complete": 0, "failed": 1, "partial": 2}[report.status]
        if args.command in {"vacancy-detail-backlog", "vacancy-detail-import"}:
            with closing(open_database(settings.database_path)) as connection:
                repository = JobRepository(connection)
                if args.command == "vacancy-detail-backlog":
                    rows = backlog(repository)
                    emit(rows[: args.limit] if args.limit else rows)
                    return 0
                if not args.input:
                    raise QueueError("Detail import requires --input")
                data = json.loads(args.input.read_text(encoding="utf-8-sig"))
                if not isinstance(data, list):
                    raise QueueError("Detail import requires a JSON array")
                outcomes = []
                for entry in data:
                    key = entry.get("id") if isinstance(entry, dict) else None
                    try:
                        if not isinstance(key, str):
                            raise QueueError("Invalid detail ID")
                        if entry.get("lookup_status") == "unavailable":
                            record_attempt(repository, key, "unavailable")
                            outcomes.append({"hiringcafe_id": key, "status": "unavailable"})
                            continue
                        job = import_detail(repository, entry)
                        record_attempt(repository, key, "enriched")
                        outcomes.append({"hiringcafe_id": job.hiringcafe_id, "status": "enriched"})
                    except (QueueError, ValidationError, AttributeError):
                        if isinstance(key, str) and repository.get(key):
                            record_attempt(repository, key, "rejected")
                        outcomes.append({"status": "rejected", "hiringcafe_id": key})
                emit(outcomes)
                return 2 if any(r["status"] == "rejected" for r in outcomes) else 0
        provider = JsonHiringCafeProvider(args.input) if args.input else None
        if args.command == "status":
            emit(
                {
                    "live": "unavailable",
                    "reason": "No standalone HiringCafe transport is configured",
                    "provider": "json" if provider else None,
                }
            )
            return 0 if provider else 1
        if args.command in {"saved-searches", "saved-jobs", "discover"} and provider is None:
            raise ProviderError("This command requires --input with a HiringCafe JSON bundle")
        if args.command == "saved-searches":
            emit(request(lambda timeout: provider.saved_searches(timeout=timeout)))
            return 0
        if args.command == "saved-jobs":
            report = DiscoveryReport(counts={}, incomplete=[])
            queries = provider.queries("saved_job")
            if not queries:
                report.incomplete.append("saved_job: no result pages supplied")
            report.jobs = list(
                {
                    job.hiringcafe_id: job
                    for query in queries
                    for job in collect(provider, "saved_job", query, report)
                }.values()
            )
            emit(report)
            return 2 if report.incomplete else 0
        if args.command == "job" and provider is not None:
            raw = request(lambda timeout: provider.detail(args.job_id, timeout=timeout))
            job = parse_vacancy(raw, "detail")
            if job.hiringcafe_id != args.job_id:
                raise ProviderError("Detail response has a different HiringCafe ID")
            emit(job)
            return 0
        with closing(open_database(settings.database_path)) as connection:
            repository = JobRepository(connection)
            match args.command:
                case "discover":
                    from .services.application_catalog import CandidateCatalog
                    from .services.application_cli import read_only
                    from .storage.candidate_repository import CandidateRepository

                    preferences = CandidateCatalog(None)
                    if settings.candidate_database_path.is_file():
                        with closing(read_only(settings.candidate_database_path)) as candidate_db:
                            preferences = CandidateCatalog(CandidateRepository(candidate_db))
                    arrangements = {
                        arrangement
                        for record, _, _ in preferences.entries.values()
                        if record.kind == "preferences"
                        and record.verification in {"verified", "self_reported"}
                        for arrangement in record.arrangements or []
                    }
                    report = discover(
                        provider,
                        repository,
                        ZoneInfo(settings.timezone),
                        salary_floor=preferences.salary_floor,
                        arrangements=arrangements or None,
                    )
                    emit(report)
                    return 2 if report.incomplete else 0
                case "job":
                    job = repository.get(args.job_id)
                    if job is None:
                        raise ProviderError("HiringCafe job ID is absent from local storage")
                    emit(job)
                case "list":
                    emit(
                        [
                            job
                            for job in repository.list_jobs()
                            if args.status is None or job.processing_status == args.status
                        ]
                    )
                case "export":
                    emit(repository.export())
        return 0
    except (ProviderError, QueueError) as exc:
        logger.error("%s", exc)
    except ValidationError:
        logger.error("Settings or input data failed validation")
    except (DatabaseError, OSError):
        logger.error("Unable to access local storage")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
