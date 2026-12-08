"""Local application CLI entry points."""

import json
import os
from contextlib import ExitStack, closing
from datetime import timedelta
from pathlib import Path
from sqlite3 import connect

from ..config import Settings
from ..integrations.google_docs import read_document
from ..integrations.google_sheets import read_sheet_range
from ..models.application import PreparationRequest, PreparationResponse, State
from ..models.materials import ATSReport, HostedDraft, HostedResponse, parse_response, seal
from ..models.native_cv import (
    CopyIdentity,
    CopyPlanInput,
    NativeHostedDraft,
    NativeHostedResponse,
    seal_native,
)
from ..storage.application_repository import APPLICATION_SCHEMA, ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from ..storage.database import open_database
from .application_browser import (
    Destination,
    inspect_browser,
    latest_observation,
    prepare_review,
    public_host,
    redacted_url,
    save_observation,
    screening_questions,
    vacancy_identity,
)
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_history import (
    REVIEW,
    GmailHistory,
    TrackerUpdate,
    export_tracker_update,
    import_evidence,
    parse_hiringcafe_history,
    parse_masterlist,
    parse_tracker,
    reconcile_history,
    resolve_history,
)
from .application_queue import ApplicationQueue
from .application_submission import (
    Confirmation,
    ScreeningAnswer,
    advance_to_review,
    answers,
    approve,
    attempts,
    execute,
    finish,
    invalidate,
    preflight,
    record_answer,
)
from .candidate import reject_duplicate_keys
from .cv_policy import validate_materials_policy
from .greenhouse_submission import GreenhouseSubmission
from .materials import list_ats, load_materials, render_materials, save_ats
from .native_cv import (
    begin_copy,
    bind_copy,
    get_native,
    native_exports,
    plan_native,
    rebind_recovered_description,
    register_native_materials,
    validate_exports,
    verify_project_links,
)
from .quality import PASSING, evaluate_quality, quality_history, quality_status, request_refinement

COMMANDS = {
    "application-submission-preflight": "Inspect current eligibility and exact submission blockers",
    "application-submission-review": "Export private field-by-field candidate review data",
    "application-screening-save": "Record an explicitly candidate-authorised screening answer",
    "application-screening-list": "Inspect private screening answers and provenance",
    "application-submission-approve": "Approve an exact reviewed submission snapshot",
    "application-submission-invalidate": "Invalidate an existing snapshot approval",
    "application-submission-execute": "Request execution of a verified submission adapter",
    "application-submission-attempts": "List durable submission attempts and outcomes",
    "application-submission-reconcile": "Record evidence resolving an uncertain attempt",
    "application-submission-evidence": "Export submission attempts and confirmation evidence",
    "application-browser-inspect": "Inspect an employer vacancy, recruitment platform and form",
    "application-browser-show": "Show the latest saved browser inspection",
    "application-browser-blockers": "Show browser and application eligibility blockers",
    "application-browser-questions": "Export screening questions for hosted preparation",
    "application-browser-prepare": "Prepare an empty-network application review preview",
    "application-tracker-import": "Read and import the existing Applications tab",
    "application-history-import": "Import minimised historical spreadsheet or Gmail evidence",
    "application-history-check": "Reconcile one application against historical evidence",
    "application-history-check-all": "Reconcile the entire application queue",
    "application-history-review": "List unresolved possible duplicate applications",
    "application-history-evidence": "Show application reconciliation evidence and revisions",
    "application-history-export": "Export current reconciliation findings as JSON",
    "application-history-resolve": "Record a candidate-authorised duplicate resolution",
    "application-tracker-export": "Export a versioned proposed tracker update",
    "application-add": "Add a local queue record using an existing vacancy",
    "application-queue": "List the application queue in priority order",
    "application-show": "Inspect a queued application and publisher assessment",
    "application-priority": "Set or clear a manual priority override",
    "application-assessment-override": "Set or clear a manual suitability override",
    "application-assessment-required": "List applications with missing or stale assessments",
    "application-transition": "Record a validated local lifecycle transition",
    "application-history": "List application history and local evidence references",
    "application-reconcile": "Reconcile prior submission history with a local evidence reference",
    "application-request": "Export a private version 1 materials preparation request",
    "application-materials": "Register a versioned materials response for review",
    "application-response-seal": "Print a fingerprinted hosted response",
    "application-materials-schema": "Print an exact materials handoff JSON schema",
    "application-ats-import": "Attach a hosted ATS result to a specific materials version",
    "application-ats-results": "Inspect stored ATS results for a materials version",
    "application-render": "Render a materials version as editable DOCX, text PDF and plain text",
    "application-native-plan": "Reserve the next materials version for a protected master copy",
    "application-native-begin": "Claim the one-time hosted copy attempt",
    "application-native-bind": "Bind the verified private hosted Google Docs copy",
    "application-native-rebind": "Rebind an unregistered manual copy after description recovery",
    "application-native-show": "Inspect the native copy reservation for a materials version",
    "application-native-register": "Register the native copy, matching exports and hosted response",
    "application-native-verify": "Verify a saved native CV against the employer materials policy",
    "application-quality-evaluate": "Evaluate and save the quality of current materials",
    "application-quality-show": "Inspect the saved quality assessment",
    "application-quality-export": "Export the quality assessment and eligibility issues as JSON",
    "application-quality-list": "List quality blockers, refinement candidates or passing materials",
    "application-refine": "Reserve a bounded hosted refinement round for the current version",
}
NO_ID = {
    "application-tracker-import",
    "application-history-import",
    "application-history-check-all",
    "application-history-review",
    "application-history-export",
    "application-add",
    "application-queue",
    "application-assessment-required",
    "application-response-seal",
    "application-materials-schema",
    "application-quality-list",
}
HISTORY = ("unknown", "clear", "previously_submitted", "submission_unverified")
SCHEMAS = {
    "screening-answer": ScreeningAnswer,
    "submission-confirmation": Confirmation,
    "browser-destination": Destination,
    "gmail-history": GmailHistory,
    "tracker-update": TrackerUpdate,
    "request": PreparationRequest,
    "response": HostedResponse,
    "draft": HostedDraft,
    "ats": ATSReport,
    "legacy-response": PreparationResponse,
    "native-response": NativeHostedResponse,
    "native-draft": NativeHostedDraft,
}


def register_application_commands(commands) -> None:
    for name, description in COMMANDS.items():
        parser = commands.add_parser(name, help=description)
        if name not in NO_ID:
            parser.add_argument("id", type=int, help="Local application ID")
        if name == "application-add":
            group = parser.add_mutually_exclusive_group(required=True)
            group.add_argument("hiringcafe_id", nargs="?")
            group.add_argument("--all", action="store_true")
        if name == "application-queue":
            parser.add_argument("--state", type=State, choices=list(State))
        if name in {"application-priority", "application-assessment-override"}:
            parser.add_argument(
                "value", type=int, nargs="?", help="Omit the value to clear the override"
            )
            parser.add_argument("--reason", required=True)
        if name == "application-transition":
            parser.add_argument("target", type=State, choices=list(State))
            parser.add_argument("--from-state", type=State, choices=list(State), required=True)
            parser.add_argument("--materials-version", type=int)
            parser.add_argument("--reference", help="Reference for an existing external event")
        if name == "application-reconcile":
            parser.add_argument("status", choices=HISTORY)
            parser.add_argument("--reference")
        if name == "application-history-import":
            parser.add_argument("--spreadsheet-id", help="Read an older Job Application Masterlist")
            parser.add_argument("--hiringcafe-tab", action="store_true")
        if name == "application-history-resolve":
            parser.add_argument("--candidate-authorised", required=True, action="store_true")
            parser.add_argument("--reference", required=True)
        if name == "application-tracker-export":
            parser.add_argument("--employer-response", action="store_true")
        if name in {"application-browser-inspect", "application-browser-prepare"}:
            parser.add_argument("--headless", action="store_true")
            parser.add_argument(
                "--channel", choices=("msedge", "chrome", "chromium"), default="msedge"
            )
        if name == "application-browser-inspect":
            parser.add_argument("--screenshot", action="store_true")
            parser.add_argument("--persistent-profile", action="store_true")
        if name == "application-browser-prepare":
            parser.add_argument("--candidate-authorised", action="store_true")
        if name in {
            "application-screening-save",
            "application-submission-approve",
            "application-submission-reconcile",
        }:
            parser.add_argument("--candidate-authorised", action="store_true", required=True)
        if name == "application-submission-approve":
            parser.add_argument("--fingerprint", required=True)
            parser.add_argument("--reference", required=True)
        if name == "application-submission-execute":
            parser.add_argument("--execute", action="store_true")
            parser.add_argument("--candidate-authorised", action="store_true")
            parser.add_argument("--fingerprint")
        if name in {
            "application-submission-preflight",
            "application-submission-review",
            "application-submission-approve",
            "application-submission-execute",
        }:
            parser.add_argument(
                "--manual", action="store_true", help="Use the candidate-operated fallback"
            )
        if name == "application-submission-reconcile":
            parser.add_argument("--attempt-id", required=True)
        if name == "application-request":
            parser.add_argument("--evidence", action="append", default=[])
            parser.add_argument(
                "--material", action="append", choices=("cv", "cover_letter", "application_answers")
            )
        if name in {
            "application-materials",
            "application-native-plan",
            "application-native-register",
        }:
            parser.add_argument(
                "--expected-version",
                type=int,
                required=True,
                help="Use 0 before registering the first materials version",
            )
        if name in {
            "application-ats-import",
            "application-ats-results",
            "application-render",
            "application-native-begin",
            "application-native-bind",
            "application-native-rebind",
            "application-native-show",
            "application-native-verify",
        }:
            parser.add_argument("--materials-version", type=int, required=True)
        if name in {"application-render", "application-materials"}:
            parser.add_argument("--local-fallback", action="store_true")
        if name in {
            "application-quality-evaluate",
            "application-quality-show",
            "application-quality-export",
        }:
            parser.add_argument("--materials-version", type=int, required=True)
        if name == "application-quality-evaluate":
            parser.add_argument("--evidence-reviewed", action="store_true")
            parser.add_argument("--plugin-unavailable", action="store_true")
        if name in {"application-quality-show", "application-quality-export"}:
            parser.add_argument("--history", action="store_true")
        if name == "application-quality-list":
            parser.add_argument(
                "--filter", choices=("issues", "refinement", "passing"), default="issues"
            )
        if name == "application-native-rebind":
            parser.add_argument("--request-id", required=True)
            parser.add_argument("--candidate-authorised", action="store_true", required=True)
        if name == "application-native-register":
            parser.add_argument("--exports-dir", required=True, type=Path)
        if name == "application-materials-schema":
            parser.add_argument("contract", choices=SCHEMAS)


def read_json(path: Path):
    try:
        return json.loads(
            path.read_text(encoding="utf-8-sig"), object_pairs_hook=reject_duplicate_keys
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise QueueError("Unable to read the application JSON input") from exc


def read_only(path: Path):
    conn = connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.execute("BEGIN")
    return conn


def queue_summary(view):
    app, job = view["application"], view["vacancy"]
    return {
        "id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "state": app.state,
        "queue_state": view["queue_state"],
        "title": job.title if job else None,
        "employer": job.employer if job else None,
        "availability": job.availability if job else None,
        "score": view["effective_score"],
        "manual_priority": app.manual_priority,
        "issues": view["issues"],
    }


def run_application(args, settings: Settings, emit) -> int:
    if args.command == "application-materials-schema":
        emit(SCHEMAS[args.contract].model_json_schema())
        return 0
    if args.command == "application-response-seal":
        if args.input is None:
            raise QueueError("Sealing a hosted response requires --input")
        data = read_json(args.input)
        if isinstance(data, dict) and "native_document" in data:
            emit(seal_native(NativeHostedDraft.model_validate(data)))
        else:
            emit(seal(HostedDraft.model_validate(data)))
        return 0
    if settings.application_database_path.resolve() in {
        settings.database_path.resolve(),
        settings.candidate_database_path.resolve(),
    }:
        raise QueueError("The application database must be separate from both source databases")
    if args.input and args.command not in {
        "application-request",
        "application-materials",
        "application-ats-import",
        "application-native-plan",
        "application-native-bind",
        "application-native-register",
        "application-history-import",
        "application-browser-inspect",
        "application-screening-save",
        "application-submission-reconcile",
    }:
        raise QueueError("--input is only used for application questions, materials or ATS results")
    with ExitStack() as stack:
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidates = None
        if settings.candidate_database_path.is_file():
            candidates = CandidateRepository(
                stack.enter_context(closing(read_only(settings.candidate_database_path)))
            )
        repo = ApplicationRepository(
            stack.enter_context(
                closing(
                    open_database(
                        settings.application_database_path,
                        schema=APPLICATION_SCHEMA,
                    )
                )
            )
        )
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        match args.command:
            case "application-submission-preflight" | "application-submission-review":
                result = preflight(queue, args.id, manual=args.manual)
                if args.command.endswith("preflight"):
                    result["snapshot"] = {
                        key: value
                        for key, value in result["snapshot"].items()
                        if key not in {"fields", "decisions"}
                    }
                emit(result)
            case "application-screening-save":
                if args.input is None:
                    raise QueueError("Screening answer requires private JSON input")
                saved = record_answer(
                    repo, args.id, ScreeningAnswer.model_validate(read_json(args.input))
                )
                try:
                    ready = advance_to_review(queue, args.id)
                except (QueueError, OSError, ValueError, KeyError, TypeError):
                    ready = False
                emit(saved | {"ready_for_review": ready})
            case "application-screening-list":
                repo.get(args.id)
                emit(answers(repo, args.id))
            case "application-submission-approve":
                if not args.reference.strip():
                    raise QueueError("Provide an explicit candidate approval reference")
                emit(approve(queue, args.id, args.fingerprint, args.reference, manual=args.manual))
            case "application-submission-invalidate":
                emit(invalidate(queue, args.id))
            case "application-submission-execute":
                if not args.execute:
                    result = preflight(queue, args.id, manual=args.manual)
                    emit({key: value for key, value in result.items() if key != "snapshot"})
                elif settings.dry_run or settings.environment == "development":
                    raise QueueError("Submission execution requires authorised production mode")
                elif not args.candidate_authorised or not args.fingerprint:
                    raise QueueError(
                        "Execution requires separate candidate authorisation and fingerprint"
                    )
                elif args.manual:
                    from .application_submission import reserve

                    attempt, snapshot = reserve(queue, args.id, args.fingerprint, manual=True)
                    emit({"attempt_id": attempt, "snapshot": snapshot})
                else:
                    folder = Path("data/submission") / f"application-{args.id}"
                    emit(
                        execute(
                            queue,
                            args.id,
                            args.fingerprint,
                            GreenhouseSubmission(folder / "receipt.png"),
                        )
                    )
            case "application-submission-attempts" | "application-submission-evidence":
                repo.get(args.id)
                emit(attempts(repo, args.id))
            case "application-submission-reconcile":
                if args.input is None:
                    raise QueueError("Reconciliation requires explicit confirmation evidence")
                confirmation = Confirmation.model_validate(read_json(args.input))
                emit(finish(queue, args.id, args.attempt_id, confirmation, recovery=True))
            case "application-browser-inspect":
                app = repo.get(args.id)
                job, _ = vacancies.resolve(app.hiringcafe_id)
                target = job.canonical_application_url or job.application_url
                if args.input:
                    destination = Destination.model_validate(read_json(args.input))
                elif target:
                    destination = Destination(
                        hiringcafe_id=job.hiringcafe_id,
                        source="hiringcafe",
                        url=target,
                        reference=job.hiringcafe_url or target,
                    )
                else:
                    raise QueueError("An evidenced employer destination handoff is required")
                try:
                    host = public_host(str(destination.url))
                    if host in {"hiringcafe.com", "www.hiringcafe.com"}:
                        raise QueueError(
                            "HiringCafe listing found; employer destination unverified"
                        )
                except ValueError as exc:
                    raise QueueError("Employer destination requires ordinary public HTTPS") from exc
                if destination.hiringcafe_id != app.hiringcafe_id:
                    raise QueueError("Employer destination belongs to another HiringCafe vacancy")
                profile = None
                if args.persistent_profile:
                    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
                    profile = base / "HiringCafeAutoapply" / "BrowserProfiles" / str(app.id)
                artifact = Path("data/browser") / f"application-{app.id}"
                result = inspect_browser(
                    job,
                    destination,
                    channel=args.channel,
                    headless=args.headless,
                    profile=profile,
                    screenshot=artifact / "inspection.png" if args.screenshot else None,
                )
                emit(
                    save_observation(
                        repo,
                        app.id,
                        result
                        | {
                            "source": destination.source,
                            "reference": redacted_url(str(destination.reference)),
                            "hiringcafe_id": app.hiringcafe_id,
                            "requested_destination": redacted_url(str(destination.url)),
                            "vacancy_fingerprint": vacancy_identity(job),
                        },
                    )
                )
            case (
                "application-browser-show"
                | "application-browser-blockers"
                | "application-browser-questions"
                | "application-browser-prepare"
            ):
                app = repo.get(args.id)
                observation = latest_observation(repo, app.id)
                if not observation:
                    raise QueueError("Inspect the employer destination first")
                if args.command == "application-browser-show":
                    emit(observation)
                elif args.command == "application-browser-blockers":
                    emit(
                        {
                            "browser": observation["browser_blockers"],
                            "eligibility": queue.view(app)["issues"],
                        }
                    )
                elif args.command == "application-browser-questions":
                    emit(screening_questions(observation))
                else:
                    emit(
                        prepare_review(
                            queue,
                            app,
                            observation,
                            authorised=args.candidate_authorised,
                            path=Path("data/browser")
                            / f"application-{app.id}"
                            / "offline-review.png",
                            channel=args.channel,
                            headless=args.headless,
                        )
                    )
            case "application-tracker-import":
                sheet = (
                    settings.application_tracker_spreadsheet_id or settings.google_spreadsheet_id
                )
                if not sheet:
                    raise QueueError("Configure the application tracker spreadsheet ID")
                values = read_sheet_range(settings, sheet, "'Applications'!A1:M", formatted=True)
                records, skipped = parse_tracker(values)
                emit(
                    import_evidence(repo, f"sheet:{sheet}:Applications", records)
                    | {"skipped": skipped}
                )
            case "application-history-import":
                if bool(args.spreadsheet_id) == bool(args.input):
                    raise QueueError("Choose one historical spreadsheet ID or hosted JSON input")
                if args.spreadsheet_id:
                    sheet = args.spreadsheet_id
                    tab = (
                        "Hiring Cafe Imports"
                        if args.hiringcafe_tab
                        else "Job Application Masterlist"
                    )
                    values = read_sheet_range(settings, sheet, f"'{tab}'!A1:AC", formatted=True)
                    parser = parse_hiringcafe_history if args.hiringcafe_tab else parse_masterlist
                    records, skipped = parser(values)
                    source_tab = "Hiring Cafe Imports" if args.hiringcafe_tab else "Masterlist"
                    emit(
                        import_evidence(repo, f"sheet:{sheet}:{source_tab}", records)
                        | {"skipped": skipped}
                    )
                else:
                    if args.hiringcafe_tab:
                        raise QueueError("--hiringcafe-tab requires a historical spreadsheet ID")
                    bundle = GmailHistory.model_validate(read_json(args.input))
                    source = "gmail:unavailable" if bundle.coverage == "unavailable" else "gmail"
                    emit(import_evidence(repo, source, bundle.records, coverage=bundle.coverage))
            case "application-history-check":
                emit(reconcile_history(queue, args.id, persist=True))
            case (
                "application-history-check-all"
                | "application-history-review"
                | "application-history-export"
            ):
                results = [
                    reconcile_history(queue, app.id, persist=args.command.endswith("check-all"))
                    for app in repo.list_applications()
                ]
                if args.command.endswith("review"):
                    results = [
                        row
                        for row in results
                        if row["outcome"] in REVIEW and not row["manual_resolution"]
                    ]
                emit(results)
            case "application-history-evidence":
                result = reconcile_history(queue, args.id)
                result["revisions"] = [
                    json.loads(payload) | {"checked_at": checked_at}
                    for checked_at, payload in repo.db.execute(
                        "SELECT checked_at,payload FROM history_reconciliations "
                        "WHERE application_id=? ORDER BY id",
                        (args.id,),
                    )
                ]
                emit(result)
            case "application-history-resolve":
                emit(resolve_history(queue, args.id, args.reference))
            case "application-tracker-export":
                emit(
                    export_tracker_update(
                        queue, repo.get(args.id), employer_response=args.employer_response
                    )
                )
            case "application-quality-evaluate":
                emit(
                    evaluate_quality(
                        queue,
                        settings,
                        args.id,
                        args.materials_version,
                        evidence_reviewed=args.evidence_reviewed,
                        plugin_unavailable=args.plugin_unavailable,
                    )
                )
            case "application-quality-show" | "application-quality-export":
                app = repo.get(args.id)
                result = quality_status(queue, app, args.materials_version) | {
                    "eligibility_issues": queue.view(app)["issues"],
                    "application_state": app.state,
                }
                if args.history:
                    result["history"] = quality_history(repo, args.id, args.materials_version)
                emit(result)
            case "application-quality-list":
                results = []
                for app in repo.list_applications():
                    result = quality_status(queue, app)
                    outcome = result["outcome"]
                    if args.filter == "passing":
                        include = outcome in PASSING
                    elif args.filter == "refinement":
                        include = outcome in {
                            "passed_with_warnings",
                            "needs_review",
                        } and result.get("ats")
                    else:
                        include = outcome != "passed"
                    if include:
                        results.append(
                            {
                                "application_id": app.id,
                                "materials_version": app.materials_version,
                                "outcome": outcome,
                                "blockers": result.get("blockers", []),
                                "warnings": result.get("warnings", []),
                                "eligibility_issues": queue.view(app)["issues"],
                            }
                        )
                emit(results)
            case "application-refine":
                emit(request_refinement(queue, args.id, settings.refinement_limit))
            case "application-add":
                identifiers = (
                    [j.hiringcafe_id for j in vacancies.jobs.list_jobs()]
                    if args.all
                    else [args.hiringcafe_id]
                )
                emit(queue.add(identifiers))
            case "application-queue" | "application-assessment-required":
                state = (
                    State.ASSESSMENT_REQUIRED
                    if args.command == "application-assessment-required"
                    else args.state
                )
                emit(
                    [
                        queue_summary(item)
                        for item in queue.queue()
                        if state is None or item["queue_state"] == state
                    ]
                )
            case "application-show":
                emit(queue.view(repo.get(args.id)))
            case "application-history":
                emit(repo.history(args.id))
            case "application-priority" | "application-assessment-override":
                field = (
                    "manual_priority" if args.command == "application-priority" else "manual_score"
                )
                emit(queue.manual_override(args.id, field, args.value, args.reason))
            case "application-transition":
                emit(
                    queue.transition(
                        args.id,
                        args.from_state,
                        args.target,
                        materials_version=args.materials_version,
                        reference=args.reference,
                    )
                )
            case "application-reconcile":
                emit(queue.reconcile(args.id, args.status, args.reference))
            case "application-request":
                questions = read_json(args.input) if args.input else []
                if not isinstance(questions, list):
                    raise QueueError("Application questions must be a JSON array")
                emit(
                    queue.preparation_request(
                        args.id, args.evidence, args.material or ["cv"], questions
                    )
                )
            case "application-materials":
                if args.input is None or args.expected_version < 0:
                    raise QueueError(
                        "Registering materials requires --input and a nonnegative version"
                    )
                response = parse_response(read_json(args.input))
                if response.cv_content and not args.local_fallback:
                    raise QueueError(
                        "Use native CV registration or explicitly select --local-fallback"
                    )
                emit(queue.register_materials(args.id, args.expected_version, response))
            case "application-ats-import":
                if args.input is None:
                    raise QueueError("Importing ATS results requires --input")
                emit(
                    save_ats(
                        repo,
                        args.id,
                        args.materials_version,
                        ATSReport.model_validate(read_json(args.input)),
                    )
                )
            case "application-ats-results":
                emit(list_ats(repo, args.id, args.materials_version))
            case "application-render":
                _, response = load_materials(repo, args.id, args.materials_version)
                if isinstance(response, NativeHostedResponse):
                    emit(native_exports(repo, args.id, args.materials_version, response))
                elif args.local_fallback:
                    emit(render_materials(repo, args.id, args.materials_version))
                else:
                    raise QueueError(
                        "No native exports for this version. "
                        "Local rendering requires --local-fallback."
                    )
            case "application-native-plan":
                if args.input is None or args.expected_version < 0:
                    raise QueueError("Native planning requires --input and a nonnegative version")
                emit(
                    plan_native(
                        repo,
                        args.id,
                        args.expected_version,
                        settings.google_cv_document_id,
                        CopyPlanInput.model_validate(read_json(args.input)),
                    )
                )
            case "application-native-begin":
                emit(begin_copy(repo, args.id, args.materials_version))
            case "application-native-bind":
                if args.input is None:
                    raise QueueError("Native copy binding requires --input")
                emit(
                    bind_copy(
                        repo,
                        args.id,
                        args.materials_version,
                        CopyIdentity.model_validate(read_json(args.input)),
                    )
                )
            case "application-native-rebind":
                emit(
                    rebind_recovered_description(
                        queue, args.id, args.materials_version, args.request_id
                    )
                )
            case "application-native-show":
                emit(get_native(repo, args.id, args.materials_version))
            case "application-native-verify":
                _, native = load_materials(repo, args.id, args.materials_version)
                if not isinstance(native, NativeHostedResponse):
                    raise QueueError("This materials version has no native CV")
                version = get_native(repo, args.id, args.materials_version)
                folder = version["exports_directory"]
                if not folder:
                    raise QueueError("Native exports have not been registered")
                exports = validate_exports(native, Path(folder))
                request = queue.load_request(args.id, native.source_request_id)
                projects = validate_materials_policy(native, request)
                document = read_document(settings, native.native_document.copy_identity.document_id)
                emit(
                    {
                        "materials_version": args.materials_version,
                        "verified_project_links": verify_project_links(
                            native, exports, document, projects
                        ),
                    }
                )
            case "application-native-register":
                if args.input is None or args.expected_version < 0:
                    raise QueueError(
                        "Native registration requires --input and a nonnegative version"
                    )
                native = NativeHostedResponse.model_validate(read_json(args.input))
                emit(
                    register_native_materials(
                        settings, queue, args.id, args.expected_version, native, args.exports_dir
                    )
                )
    return 0
