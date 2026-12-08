"""Opt-in file-scoped bridge commands and private response import."""

from contextlib import ExitStack, closing
from datetime import timedelta
from pathlib import Path
from sqlite3 import connect

from ..integrations.google_bridge import GoogleBridge, bootstrap, bridge_session, connect_bridge
from ..models.orchestration import ExportManifest, LeaseGrant, OrchestrationResponse
from ..storage.application_repository import APPLICATION_SCHEMA, ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from ..storage.database import open_database
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_queue import ApplicationQueue
from .bridge import CHANNELS, PreparationPolicy, recover_preparation, set_policy, sync_bridge
from .orchestration import import_response, read_json, runner_lock


def register(commands):
    commands.add_parser("bridge-schema", help="Print dedicated workbook headers and policy schema")
    check = commands.add_parser(
        "bridge-check", help="Check file-scoped access to dedicated bridge files"
    )
    check.add_argument("--authorize", action="store_true")
    init = commands.add_parser("bridge-bootstrap", help="Create dedicated private bridge files")
    init.add_argument("--authorize", action="store_true")
    commands.add_parser("bridge-init", help="Initialise the dedicated bridge tabs")
    master = commands.add_parser(
        "bridge-grant-master", help="Select the protected master in Picker"
    )
    master.add_argument("--authorize", action="store_true", required=True)
    policy = commands.add_parser(
        "bridge-policy", help="Record or revoke candidate preparation approval"
    )
    policy.add_argument("--candidate-authorised", action="store_true", required=True)
    policy.add_argument("--revoke", action="store_true")
    sync = commands.add_parser(
        "bridge-sync", help="Retrieve responses and publish approved bridge requests"
    )
    sync.add_argument("--worker", required=True)
    sync.add_argument("--request-id", action="append", default=[])
    sync.add_argument("--publish-pending", action="store_true")
    recover = commands.add_parser("bridge-recover-preparation", help="Recover typed ATS bindings")
    recover.add_argument("--row", type=int, required=True)
    recover.add_argument("--response-id", required=True)
    recover.add_argument("--candidate-authorised", action="store_true", required=True)
    commands.add_parser(
        "bridge-import-file", help="Import an existing genuine private response file"
    )


def run(args, settings, emit):
    if args.command == "bridge-schema":
        emit(
            {
                "channels": CHANNELS,
                "preparation_policy": PreparationPolicy.model_json_schema(),
                "export_manifest": ExportManifest.model_json_schema(),
                "lease_grant": LeaseGrant.model_json_schema(),
            }
        )
        return 0
    if settings.application_database_path.resolve() in {
        settings.database_path.resolve(),
        settings.candidate_database_path.resolve(),
    }:
        raise QueueError("The application database must be separate from both source databases")
    with runner_lock(settings.orchestration_directory), ExitStack() as stack:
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
        if args.command == "bridge-policy":
            if args.revoke == bool(args.input):
                raise QueueError("Choose either a private policy input or explicit revocation")
            policy = PreparationPolicy.model_validate(read_json(args.input)) if args.input else None
            emit({"policy_id": set_policy(repo, policy), "active": policy is not None})
            return 0
        if args.command == "bridge-bootstrap":
            with bridge_session(settings, authorize=args.authorize) as session:
                emit(bootstrap(session, repo, settings))
            return 0
        if args.command == "bridge-grant-master":
            with bridge_session(settings, authorize=True, select_master=True) as session:
                client = GoogleBridge(session, settings)
                client.check()
                document = client.document(settings.google_cv_document_id)
                if document.get("documentId") != settings.google_cv_document_id:
                    raise QueueError("Picker did not verify access to the protected master")
            emit({"status": "verified", "resource": "protected_master"})
            return 0
        if args.command in {"bridge-init", "bridge-check"}:
            with connect_bridge(settings, authorize=getattr(args, "authorize", False)) as client:
                if args.command == "bridge-init":
                    client.init_tabs(CHANNELS)
                else:
                    client.check()
            emit({"status": "verified"})
            return 0
        vacancies = VacancyCatalog(
            stack.enter_context(closing(open_database(settings.database_path)))
        )
        candidate = None
        path = settings.candidate_database_path
        if path.is_file():
            db = stack.enter_context(
                closing(connect(path.resolve().as_uri() + "?mode=ro", uri=True))
            )
            candidate = CandidateRepository(db)
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidate),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        if args.command == "bridge-import-file":
            if args.input is None or not Path(args.input).is_file():
                raise QueueError("Provide the genuine hosted response JSON with --input")
            response = OrchestrationResponse.model_validate(read_json(args.input))
            emit(
                {
                    "status": import_response(
                        settings, queue, settings.orchestration_directory, response
                    ),
                    "response_id": response.response_id,
                }
            )
            return 0
        with connect_bridge(settings) as client:
            if args.command == "bridge-recover-preparation":
                if args.row < 2:
                    raise QueueError("Recovery requires a response data row")
                emit(recover_preparation(queue, settings, client, args.row, args.response_id))
                return 0
            results = sync_bridge(
                queue,
                settings,
                client,
                args.worker,
                args.request_id,
                publish_pending=args.publish_pending,
            )
        emit(results)
        return (
            2
            if any(
                item.get("status") in {"rejected", "blocked"}
                for values in results.values()
                for item in values
            )
            else 0
        )
