"""Unattended preparation cycles. No submission call is reachable here."""

import json
import logging
import os
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from sqlite3 import Error as DatabaseError
from sqlite3 import connect
from time import monotonic, sleep
from urllib.parse import urlsplit

from pydantic import ValidationError

from ..integrations.google_docs import read_document
from ..integrations.google_sheets import read_queue, read_sheet_range
from ..integrations.hiringcafe import ProviderError
from ..models.application import State, fingerprint
from ..models.materials import ATSReport
from ..models.native_cv import NativeHostedResponse
from ..models.orchestration import (
    REQUEST_HEADERS,
    REQUEST_TAB,
    RESPONSE_HEADERS,
    RESPONSE_TAB,
    OrchestrationRequest,
    OrchestrationResponse,
    PreparationEnvelope,
    ScreeningResponse,
    SuitabilityResponse,
    TrackerReceipt,
)
from ..storage.application_repository import APPLICATION_SCHEMA, ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from ..storage.database import open_database
from .application_browser import (
    Destination,
    inspect_browser,
    latest_observation,
    public_host,
    redacted_url,
    save_observation,
    screening_questions,
    vacancy_identity,
)
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_history import (
    export_tracker_update,
    import_evidence,
    parse_tracker,
    reconcile_history,
)
from .application_queue import STOP, SUBMISSION, ApplicationQueue
from .application_submission import advance_to_review, answers, preflight
from .candidate import reject_duplicate_keys
from .hq_scope import employer_allowed
from .master_cv import read_paragraphs
from .materials import save_ats
from .native_cv import register_native_materials
from .quality import durable_evidence_review, evaluate_quality, quality_status
from .sync import queue_bundle, read_handoff, reconcile

LOGGER = logging.getLogger(__name__)
MAX_HANDOFF_BYTES = 16 * 1024 * 1024


def instant():
    return datetime.now(UTC)


def safe_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".pending-", delete=False
        ) as target:
            temporary = Path(target.name)
            json.dump(value, target, ensure_ascii=False, indent=2)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def read_json(path):
    with path.open("rb") as source:
        data = source.read(MAX_HANDOFF_BYTES + 1)
    if len(data) > MAX_HANDOFF_BYTES:
        raise ValueError("Private handoff exceeds the supported size")
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=reject_duplicate_keys)


@contextmanager
def runner_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "runner.lock").open("a+b") as file:
        if file.seek(0, 2) == 0:
            file.write(b"0")
            file.flush()
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise QueueError("Another orchestration runner already holds the lock") from exc
        yield


def schema_report():
    return {
        "request_tab": REQUEST_TAB,
        "request_headers": REQUEST_HEADERS,
        "response_tab": RESPONSE_TAB,
        "response_headers": RESPONSE_HEADERS,
        "request": OrchestrationRequest.model_json_schema(),
        "response": OrchestrationResponse.model_json_schema(),
        "completed_payloads": {
            kind: model.model_json_schema()
            for kind, model in {
                "suitability": SuitabilityResponse,
                "preparation": PreparationEnvelope,
                "screening": ScreeningResponse,
                "tracker_update": TrackerReceipt,
            }.items()
        },
    }


def screening_scope(payload):
    """Keep substantive vacancy/form/evidence context, ignore board URL changes."""
    vacancy = payload.get("vacancy")
    if (
        not isinstance(vacancy, dict)
        or not payload.get("browser_fingerprint")
        or not payload.get("questions")
    ):
        return None
    return fingerprint(
        {
            **payload,
            "vacancy": {key: value for key, value in vacancy.items() if key != "hiringcafe_url"},
        }
    )


def issue_request(repo, directory, app, kind, payload):
    values = {
        "version": 1,
        "kind": kind,
        "application_id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "payload": payload,
    }
    digest = fingerprint(values)
    envelope = OrchestrationRequest(
        **values, request_id=digest, request_fingerprint=digest, created_at=instant()
    )
    with repo.db as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        # A normal preparation version has one owner even if discovery, HQ,
        # or a later candidate snapshot proposes different content. Explicit
        # recovery follows its own existing, audited contract.
        if (
            kind == "preparation"
            and "expected_version" in payload
            and not payload.get("export_recovery")
            and not payload.get("export_capture")
            and "typed_recovery" not in payload
        ):
            for (raw,) in db.execute("SELECT payload FROM orchestration_requests"):
                prior = OrchestrationRequest.model_validate_json(raw)
                if (
                    prior.kind == "preparation"
                    and prior.application_id == app.id
                    and prior.payload.get("expected_version") == payload["expected_version"]
                    and prior.request_id != digest
                    and request_status(repo, prior.request_id) != "superseded"
                ):
                    raise QueueError(
                        "Preparation already reserved for this materials version; "
                        "reconcile the existing request before changing it"
                    )
        if kind == "screening" and (scope := screening_scope(payload)):
            for (raw,) in db.execute("SELECT payload FROM orchestration_requests ORDER BY rowid"):
                prior = OrchestrationRequest.model_validate_json(raw)
                if (
                    prior.kind == "screening"
                    and prior.application_id == app.id
                    and prior.hiringcafe_id == app.hiringcafe_id
                    and screening_scope(prior.payload) == scope
                    and request_status(repo, prior.request_id) != "superseded"
                ):
                    envelope, digest = prior, prior.request_id
                    break
        count = db.execute(
            "INSERT OR IGNORE INTO orchestration_requests VALUES (?,?)",
            (digest, envelope.model_dump_json()),
        ).rowcount
        if not count:
            envelope = OrchestrationRequest.model_validate_json(
                db.execute(
                    "SELECT payload FROM orchestration_requests WHERE request_id=?", (digest,)
                ).fetchone()[0]
            )
    path = directory / "outbox" / f"{digest}.json"
    if not path.exists():
        safe_write(path, envelope.model_dump(mode="json"))
    return int(count), envelope


def vacancy_payload(job):
    return job.model_dump(
        mode="json",
        include={
            "hiringcafe_id",
            "employer",
            "title",
            "location",
            "working_arrangement",
            "description",
            "hiringcafe_url",
            "salary_minimum",
            "salary_maximum",
            "currency",
        },
    )


def request_status(repo, request_id):
    if repo.db.execute(
        "SELECT 1 FROM retired_native_reservations WHERE orchestration_request_id=?",
        (request_id,),
    ).fetchone():
        return "superseded"
    updates = repo.db.execute(
        "SELECT status FROM orchestration_responses WHERE request_id=? ORDER BY rowid DESC",
        (request_id,),
    ).fetchall()
    if any(status == "completed" for (status,) in updates):
        return "completed"
    return updates[0][0] if updates else "pending"


def bind_bridge_ats_digest(ats, native, *, verified_manifest):
    """Normalise a validated native seal to the local materials fingerprint."""
    digest = fingerprint(native.model_dump(mode="json"))
    if ats.materials_fingerprint == digest:
        return ats
    if verified_manifest and ats.materials_fingerprint == native.response_fingerprint:
        return ats.model_copy(update={"materials_fingerprint": digest})
    raise QueueError("Hosted ATS materials fingerprint does not match the native response")


def validate_writing_review(review, version):
    """Validate the declared review and provenance without changing older contracts."""
    criteria = {"relevance": 25, "voice": 25, "evidence": 20, "originality": 20, "clarity": 10}
    scores = review.get("scores")
    valid = (
        isinstance(scores, dict)
        and set(scores) == set(criteria)
        and all(type(scores[k]) is int and 0 <= scores[k] <= limit for k, limit in criteria.items())
        and sum(scores.values()) >= 85
        and review.get("unsupported_claims") is False
        and review.get("private_disclosures") is False
        and review.get("write_like_me_invoked") is True
        and isinstance(review.get("style_source_reference"), str)
        and bool(review["style_source_reference"].strip())
        and type(review.get("revision_attempts")) is int
        and 0 <= review["revision_attempts"] <= 2
    )

    def reference(key):
        value = review.get(key)
        return isinstance(value, str) and bool(value.strip())

    if version == 1:
        valid = valid and reference("independent_reviewer_reference")
    elif version == 2:
        mode = review.get("review_mode")
        valid = valid and (
            (
                mode == "independent"
                and reference("independent_reviewer_reference")
                and not review.get("self_review_reference")
            )
            or (
                mode == "structured_self_review"
                and reference("self_review_reference")
                and not review.get("independent_reviewer_reference")
            )
        )
    else:
        valid = False
    if not valid:
        raise QueueError("Writing quality or plugin provenance requires review")


def import_response(
    settings, queue, directory, response, *, bridge_verified=False, dispatch_outcome=None
):
    repo = queue.repo
    if repo.db.execute(
        "SELECT 1 FROM orchestration_responses WHERE response_id=?", (response.response_id,)
    ).fetchone():
        return "replay"
    stored = repo.db.execute(
        "SELECT payload FROM orchestration_requests WHERE request_id=?", (response.request_id,)
    ).fetchone()
    if not stored:
        raise QueueError("Response has no locally issued orchestration request")
    if request_status(repo, response.request_id) == "superseded":
        raise QueueError("Orchestration request was superseded")
    if (
        not bridge_verified
        and repo.db.execute(
            "SELECT 1 FROM bridge_dispatches WHERE request_id=?", (response.request_id,)
        ).fetchone()
    ):
        raise QueueError("Managed bridge responses require a verified lease")
    request = OrchestrationRequest.model_validate_json(stored[0])
    if "typed_recovery" in request.payload and not bridge_verified:
        raise QueueError("Typed recovery requires a verified local recovery dispatch")
    if (
        request.request_fingerprint != response.request_fingerprint
        or request.kind != response.kind
        or response.published_at < request.created_at
        or response.published_at > instant()
    ):
        raise QueueError("Response does not match its exact request, kind or publication time")
    if request_status(repo, request.request_id) == "completed":
        raise QueueError("This orchestration request already has a completed response")
    if response.status == "completed":
        app = repo.get(request.application_id)
        if app.hiringcafe_id != request.hiringcafe_id:
            raise QueueError("Orchestration request belongs to a different vacancy")
        if request.kind == "suitability":
            result = SuitabilityResponse.model_validate(response.payload)
            job, _ = queue.vacancies.resolve(app.hiringcafe_id)
            digest = fingerprint(vacancy_payload(job))
            if (
                digest != result.vacancy_fingerprint
                or digest != request.payload["vacancy_fingerprint"]
            ):
                raise QueueError("Suitability evidence refers to a changed vacancy")
            with queue.vacancies.db as db:
                db.execute(
                    "INSERT OR IGNORE INTO published_assessments VALUES (?,?,?,?,?,?)",
                    (
                        app.hiringcafe_id,
                        f"hosted:{response.response_id}",
                        response.published_at.astimezone(UTC).isoformat(),
                        "detail",
                        f"review:{request.request_id}",
                        json.dumps({"score": result.score, "skills_gaps": result.skills_gaps}),
                    ),
                )
        elif request.kind == "preparation":
            result = PreparationEnvelope.model_validate(response.payload)
            native = NativeHostedResponse.model_validate(result.native_response)
            ats = ATSReport.model_validate(result.ats_report)
            ats = bind_bridge_ats_digest(
                ats,
                native,
                verified_manifest=bridge_verified and result.export_manifest is not None,
            )
            preparation = queue.load_request(app.id, native.source_request_id)
            if (
                native.source_request_id != request.payload["preparation"]["request_id"]
                or ats.source_request_id != native.source_request_id
                or ats.job_description_fingerprint != fingerprint(preparation.vacancy.description)
                or ats.final.source_text_fingerprint != fingerprint(native.cv_content)
                or ats.final.assessed_text_fingerprint != fingerprint(native.cv_content)
                or native.native_document.final_ats_fingerprint
                != fingerprint(ats.final.model_dump(mode="json"))
            ):
                raise QueueError("Hosted materials and ATS assessment do not match")
            if ats.version >= 2:
                from .ats_baseline import original_text
                from .hybrid_ats import validate_hybrid

                baseline = original_text(
                    settings, ats.version, native.native_document.source_fingerprint
                )
                validate_hybrid(ats, preparation, native.cv_content, baseline)
            saved = register_native_materials(
                settings,
                queue,
                app.id,
                request.payload["expected_version"],
                native,
                directory / "exports" / request.request_id,
            )
            save_ats(repo, app.id, saved.materials_version, ats)
        elif request.kind == "screening":
            result = ScreeningResponse.model_validate(response.payload)
            allowed = {question["id"] for question in request.payload["questions"]}
            if (result.suggestions.keys() | set(result.unsupported_question_ids)) - allowed:
                raise QueueError("Hosted screening response contains unknown question identifiers")
            if request.payload.get("screening_evidence_version") is not None or bridge_verified:
                from .screening_evidence import (
                    validate_screening_context,
                    validate_screening_result,
                )

                context = validate_screening_context(queue, settings, request)
                validate_screening_result(context, result)
            elif "writing_quality_version" in request.payload:
                validate_writing_review(
                    result.quality_review or {}, request.payload["writing_quality_version"]
                )
        else:
            result = TrackerReceipt.model_validate(response.payload)
            if result.status_fingerprint != request.payload["status_fingerprint"]:
                raise QueueError("Tracker receipt does not match the proposed update")
    with repo.db as db:
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            (
                response.response_id,
                response.request_id,
                response.status,
                response.model_dump_json(),
            ),
        )
        if dispatch_outcome:
            db.execute("UPDATE bridge_dispatches SET status=? WHERE id=?", dispatch_outcome)
    return response.status


def process_inbox(settings, queue, directory):
    results = []
    for path in sorted((directory / "inbox").glob("*.json")):
        try:
            response = OrchestrationResponse.model_validate(read_json(path))
            outcome = import_response(settings, queue, directory, response)
            results.append({"response_id": response.response_id, "status": outcome})
        except (OSError, ValueError, QueueError, ProviderError, ValidationError) as exc:
            results.append({"entry": path.name, "status": "rejected", "reason": type(exc).__name__})
    return results


def stage_hosted_sheet(settings, directory):
    sheet = settings.application_tracker_spreadsheet_id or settings.google_spreadsheet_id
    if not sheet:
        raise QueueError("Configure the spreadsheet hosting the approved orchestration tabs")
    rows = read_sheet_range(settings, sheet, f"'{RESPONSE_TAB}'!A1:J", formatted=True)
    if not rows or tuple(rows[0]) != RESPONSE_HEADERS:
        raise QueueError("Proposed orchestration response headers are missing or do not match")
    staged = 0
    for raw in rows[1:]:
        if not any(raw):
            continue
        row = dict(zip(RESPONSE_HEADERS, [str(v).strip() for v in raw], strict=False))
        digest = row.get("response_id", "")
        if not re_digest(digest):
            raise QueueError("Hosted response row has an invalid identifier")
        path = directory / "inbox" / f"{digest}.json"
        if path.exists():
            envelope = OrchestrationResponse.model_validate(read_json(path))
        else:
            url = urlsplit(row.get("payload_document_url", ""))
            parts = url.path.strip("/").split("/")
            if (
                url.scheme != "https"
                or url.netloc != "docs.google.com"
                or len(parts) not in {3, 4}
                or parts[:2] != ["document", "d"]
                or (len(parts) == 4 and parts[3] != "edit")
                or parts[2] == settings.google_cv_document_id
            ):
                raise QueueError("Hosted response needs a separate Google Docs payload")
            text = "\n".join(
                item["text"] for item in read_paragraphs(read_document(settings, parts[2]))
            )
            envelope = OrchestrationResponse.model_validate(
                json.loads(text, object_pairs_hook=reject_duplicate_keys)
            )
        if (
            row.get("schema_version") != "1"
            or envelope.response_id != digest
            or envelope.request_id != row.get("request_id")
            or envelope.request_fingerprint != row.get("request_fingerprint")
            or envelope.kind != row.get("response_kind")
            or envelope.status != row.get("processing_status")
            or (envelope.error_code or "") != row.get("error_code", "")
            or fingerprint(envelope.payload) != row.get("payload_fingerprint")
            or datetime.fromisoformat(row.get("published_at", "")) != envelope.published_at
        ):
            raise QueueError("Hosted response row differs from the document envelope")
        if not path.exists():
            safe_write(path, envelope.model_dump(mode="json"))
            staged += 1
    return staged


def re_digest(value):
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def inspection_queue(queue, directory, *, discovery_failed):
    """Prioritise selected work and rotate inconclusive checks without research."""
    from .destination_recovery import recovery_plan, selected_applications
    from .local_hq import active_claim

    selected = selected_applications(queue)
    views = queue.queue()
    plan = recovery_plan(
        queue,
        directory,
        100000,
        include_candidate_pending=True,
        include_existing=True,
        include_observed=True,
        selected_ids=selected,
        views=views,
    )
    eligible = {row["application_id"] for row in plan["offers"]}
    rows = []
    for view in views:
        app, job = view["application"], view["vacancy"]
        if (
            not job
            or app.id not in eligible
            or not employer_allowed(job.employer)
            or active_claim(queue, app.id)
        ):
            continue
        if inspection_target(queue, directory, app, job) is None:
            continue
        observed = latest_observation(queue.repo, app.id) or {}
        rows.append((app.id not in selected, observed.get("observed_at", ""), view))
    return [row[2] for row in sorted(rows, key=lambda row: (row[0], row[1]))]


def inspection_retry_at(observation):
    observed = datetime.fromisoformat(observation["observed_at"])
    retry = timedelta(days=1)
    # An open listing does not establish access to its application form.
    # Retry incomplete form inspection separately from daily vacancy checks.
    if observation.get("availability") == "unknown" or (
        observation.get("availability") == "open" and not observation.get("form_accessible")
    ):
        restricted = {
            "captcha_or_access_challenge",
            "manual_authentication_required",
            "employer_access_restricted",
        }
        retry = (
            timedelta(hours=1)
            if restricted.intersection(observation.get("browser_blockers", []))
            else timedelta(minutes=10)
        )
        if observation.get("http_status") == 429:
            retry = timedelta(days=1)
    return observed + retry


def inspection_target(queue, directory, app, job, *, respect_cooldown=True):
    """Only use an evidenced employer destination, never an inferred URL."""
    current = latest_observation(queue.repo, app.id)
    path = directory / "destinations" / f"{app.id}.json"
    if current and current.get("vacancy_fingerprint") == vacancy_identity(job):
        observed = datetime.fromisoformat(current["observed_at"])
        changed = path.is_file() and path.stat().st_mtime > observed.timestamp()
        if (
            respect_cooldown and not changed
            and observed <= instant() < inspection_retry_at(current)
        ):
            return None
    if path.exists():
        target = Destination.model_validate(read_json(path))
    elif job.canonical_application_url:
        target = Destination(
            hiringcafe_id=app.hiringcafe_id,
            url=job.canonical_application_url,
            reference=job.hiringcafe_url or job.canonical_application_url,
            source="hiringcafe",
        )
    elif getattr(job, "application_url", None):
        from .destination_recovery import employer_url

        if not employer_url(job.application_url):
            return None
        target = Destination(
            hiringcafe_id=app.hiringcafe_id,
            url=job.application_url,
            reference=job.hiringcafe_url or job.application_url,
            source="hiringcafe",
        )
    elif (
        current
        and current.get("hiringcafe_id") == app.hiringcafe_id
        and current.get("title_matches")
        and current.get("employer_matches")
        and current.get("requisition") != "differs"
        and current.get("requested_destination") in current.get("visited", [])
        and current.get("destination_fingerprint") == fingerprint(current.get("destination"))
        and current.get("vacancy_fingerprint") == vacancy_identity(job)
        and public_host(current["requested_destination"]) == public_host(current["destination"])
    ):
        target = Destination(
            hiringcafe_id=app.hiringcafe_id,
            url=current["requested_destination"],
            reference=current["reference"],
            source=current["source"],
        )
    else:
        return None
    cooldown = directory / "destination-attempts" / f"{app.id}.json"
    if respect_cooldown and cooldown.exists():
        blocked = read_json(cooldown)
        until = blocked.get("rate_limited_until")
        if (
            until
            and instant() < datetime.fromisoformat(until)
            and public_host(str(target.url)) == blocked.get("rate_limited_host")
        ):
            return None
    return target


def inspect_if_due(queue, directory, app, job):
    target = inspection_target(queue, directory, app, job)
    if target is None:
        return False
    return inspect_target(queue, app, job, target)


def inspect_target(queue, app, job, target):
    if target.hiringcafe_id != app.hiringcafe_id or public_host(str(target.url)) in {
        "hiringcafe.com",
        "www.hiringcafe.com",
    }:
        raise QueueError("Employer destination is not bound to this HiringCafe vacancy")
    from .public_posting import verify as verify_public

    result = verify_public(job, target)
    if not result or result.get("http_status") != 429:
        from .employer_inspection import combine

        browser_target = target
        if result and result.get("availability") == "open":
            browser_target = target.model_copy(update={"url": result["destination"]})
        result = combine(result, inspect_browser(job, browser_target, headless=True))
    save_observation(
        queue.repo,
        app.id,
        result
        | {
            "source": target.source,
            "reference": redacted_url(str(target.reference)),
            "hiringcafe_id": app.hiringcafe_id,
            "vacancy_fingerprint": vacancy_identity(job),
            "requested_destination": redacted_url(str(target.url)),
        },
    )
    return True


def review_application(
    settings, queue, directory, app, *, allow_browser, refresh_quality, evidence, source_checks_ok
):
    history = reconcile_history(queue, app.id, persist=True)
    view = queue.view(app)
    job = view["vacancy"]
    if job is None:
        return (
            {
                "application_id": app.id,
                "blockers": ["vacancy_unavailable"],
                "next_action": "inspect_vacancy_identity",
            },
            0,
            False,
        )
    active = app.state not in STOP | SUBMISSION and job.availability != "closed"
    created = 0
    inspected = False
    worker_status = {}
    if active and allow_browser:
        inspected = inspect_if_due(queue, directory, app, job)
        if inspected:
            queue.now = instant()
            view = queue.view(app)
            job = view["vacancy"]
            active = job.availability != "closed"
    observation = latest_observation(queue.repo, app.id)
    confirmed = answers(queue.repo, app.id)
    questions = (
        [
            question
            for question in screening_questions(observation)
            if question["id"] not in confirmed
        ]
        if observation
        else []
    )
    quality = quality_status(queue, app)
    durable_review = (
        active
        and app.materials_version
        and quality["outcome"] in {"not_assessed", "needs_review"}
        and durable_evidence_review(settings, queue, app)
    )
    if (
        active
        and app.materials_version
        and (quality["outcome"] == "not_assessed" or refresh_quality or durable_review)
    ):
        quality = evaluate_quality(
            queue,
            settings,
            app.id,
            app.materials_version,
            evidence_reviewed=bool(
                durable_review
                or (
                    quality.get("evidence_reviewed")
                    and quality.get("materials_fingerprint") == app.materials_fingerprint
                )
            ),
        )
    scope = vacancy_payload(job)
    candidates = []
    if active and view["effective_score"] is None:
        requested = {"vacancy": scope, "vacancy_fingerprint": fingerprint(scope)}
        assessment = view["assessment"]
        if assessment.reason in {"stale", "conflicting"} and assessment.observations:
            latest = assessment.observations[0]["observed_at"]
            requested["assessment_basis"] = fingerprint(
                [item for item in assessment.observations if item["observed_at"] == latest]
            )
        candidates.append(("suitability", requested))
    screening_blocker = None
    if active and questions:
        from .screening_evidence import screening_context

        try:
            context = screening_context(queue, settings, app, questions)
        except QueueError as exc:
            screening_blocker = str(exc)
        else:
            candidates.append(
                (
                    "screening",
                    {
                        "vacancy": scope,
                        "browser_fingerprint": observation["fingerprint"],
                        "questions": questions,
                        **context,
                    },
                )
            )
    blockers = list(view["issues"])
    if screening_blocker:
        blockers.append(screening_blocker)
    description_missing = not (job.description or "").strip()
    if active and description_missing:
        blockers.append("vacancy_description_missing")
    if observation:
        blockers.extend(
            item
            for item in observation["browser_blockers"]
            if item != "candidate_input_or_screening_review"
        )
        if observation["platform"] != "greenhouse":
            blockers.append("submission_platform_inspection_only")
    else:
        blockers.append("employer_destination_unverified")
    if (
        active
        and not app.materials_version
        and not description_missing
        and not view["issues"]
        and source_checks_ok
        and observation
        and observation["platform"] == "greenhouse"
        and view.get("employer_availability")
    ):
        if evidence:
            preparation = queue.preparation_request(
                app.id,
                evidence,
                ["cv", "application_answers"] if questions else ["cv"],
                questions,
            )
            candidates.append(
                (
                    "preparation",
                    {
                        "preparation": preparation.model_dump(mode="json"),
                        "expected_version": 0,
                    },
                )
            )
        else:
            blockers.append("approved_candidate_evidence_selection_missing")
    update = None
    try:
        update = export_tracker_update(queue, queue.repo.get(app.id)).model_dump(mode="json")
    except QueueError:
        # Most applications naturally have no outward status yet.
        if app.materials_version:
            blockers.append("tracker_update_unavailable")
    if update:
        candidates.append(("tracker_update", update))
    for kind, payload in candidates:
        added, request = issue_request(queue.repo, directory, app, kind, payload)
        created += added
        worker_status[kind] = {
            "request_id": request.request_id,
            "status": request_status(queue.repo, request.request_id),
        }
    readiness = preflight(queue, app.id)
    blockers.extend(readiness["blockers"])
    manual_platform = {
        "additional_attachments_require_manual_submission",
        "submission_platform_inspection_only",
        "greenhouse_native_final_action_unverified",
        "ashby_submission_requires_captcha_review",
    }
    requires_manual = bool(observation and manual_platform.intersection(readiness["blockers"]))
    if app.state == State.UNVERIFIED:
        blockers.append("submission_confirmation_requires_reconciliation")
    if not source_checks_ok:
        blockers.append("current_source_check_unavailable")
    must_resolve = sorted(set(blockers) - (manual_platform if requires_manual else set()))
    if requires_manual:
        must_resolve = sorted(
            set(must_resolve) | set(preflight(queue, app.id, manual=True)["blockers"])
        )
    ready = not must_resolve and active
    if ready:
        checked = preflight(queue, app.id, manual=True) if requires_manual else readiness
        ready = advance_to_review(queue, app.id, checked=checked) or app.state == State.APPROVED
        app = queue.repo.get(app.id)
    if ready:
        next_action = "candidate_review_and_explicit_approval"
    elif app.state in {State.SUBMITTING, State.SUBMITTED, State.UNVERIFIED}:
        next_action = "inspect_submission_evidence"
    elif not active:
        next_action = "closed_or_inactive"
    elif view["effective_score"] is None:
        next_action = "await_hosted_suitability"
    elif not observation:
        next_action = "verify_employer_destination"
    elif view["issues"]:
        next_action = "resolve_eligibility_and_history"
    elif description_missing:
        next_action = "retrieve_hiringcafe_vacancy_details"
    elif not app.materials_version:
        next_action = "await_hosted_preparation"
    else:
        next_action = "resolve_candidate_questions_or_quality_blockers"
    return (
        {
            "application_id": app.id,
            "hiringcafe_id": app.hiringcafe_id,
            "employer": job.employer,
            "role": job.title,
            "suitability_score": view["effective_score"],
            "working_arrangement": job.working_arrangement,
            "working_arrangement_source": "hiringcafe_discovery"
            if job.working_arrangement
            else None,
            "availability": job.availability,
            "employer_availability": view.get("employer_availability"),
            "reconciliation": history["outcome"],
            "history_status": history["history_status"],
            "materials_version": app.materials_version,
            "materials_url": readiness["snapshot"]["materials_url"],
            "quality": quality["outcome"],
            "ats_structure_score": (
                quality["ats"]["final"]["structure_score"] if quality.get("ats") else None
            ),
            "screening_questions": [
                {
                    "label": row["label"],
                    "requirement": row["requirement"],
                    "category": row["category"],
                }
                for row in readiness["snapshot"]["fields"]
                if row["value"] is None and row["candidate_input"]
            ],
            "blockers": must_resolve,
            "ready_for_approval": ready,
            "next_action": next_action,
            "manual_submission_required": requires_manual,
            "track": "stretch" if job.processing_status == "secondary" else "standard",
            "hosted_requests": worker_status,
            "proposed_tracker_update": update,
        },
        created,
        inspected,
    )


ENQUEUE_BATCH_SIZE = 50


def enqueue_discovered(queue, identifiers):
    """Enqueue by atomic batches; split only failed batches to isolate conflicts."""
    enqueued = set()
    conflicts = []

    def apply(batch):
        try:
            enqueued.update(app.id for app in queue.add(batch))
        except QueueError:
            if len(batch) == 1:
                conflicts.append(batch[0])
                return
            midpoint = len(batch) // 2
            apply(batch[:midpoint])
            apply(batch[midpoint:])

    for start in range(0, len(identifiers), ENQUEUE_BATCH_SIZE):
        apply(identifiers[start : start + ENQUEUE_BATCH_SIZE])
    return enqueued, conflicts


def cycle(
    settings,
    directory,
    *,
    input_path=None,
    read_response_tab=False,
    browser_budget=0,
    refresh_quality=False,
    evidence=(),
    bridge_worker=None,
    bridge_receive_only=False,
):
    from .recruitment import coverage_needs_attention, poll_recruitment

    started = instant()
    stage_start = monotonic()
    timings = {}

    def checkpoint(name):
        nonlocal stage_start
        stamp = monotonic()
        timings[name] = round(stamp - stage_start, 3)
        stage_start = stamp
        LOGGER.info("Orchestration stage %s: %.3fs", name, timings[name])

    failures = []
    created = 0
    scans = 0
    bridge_result = None
    preparation_batch = None
    public_detail_result = None
    employer_feed_result = None
    if settings.application_database_path.resolve() in {
        settings.database_path.resolve(),
        settings.candidate_database_path.resolve(),
    }:
        raise QueueError("The application database must be separate from both source databases")
    with ExitStack() as stack:
        vacancies = VacancyCatalog(
            stack.enter_context(
                closing(open_database(settings.database_path, concurrent_readers=True))
            )
        )
        repo = ApplicationRepository(
            stack.enter_context(
                closing(
                    open_database(
                        settings.application_database_path,
                        schema=APPLICATION_SCHEMA,
                        concurrent_readers=True,
                    )
                )
            )
        )
        candidates = None
        if settings.candidate_database_path.is_file():
            uri = settings.candidate_database_path.resolve().as_uri() + "?mode=ro"
            candidate_database = stack.enter_context(closing(connect(uri, uri=True, timeout=15)))
            candidate_database.execute("BEGIN")
            candidates = CandidateRepository(candidate_database)
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        recruitment = poll_recruitment(repo, settings, directory)
        if coverage_needs_attention(recruitment):
            failures.append({"stage": "recruitment", "reason": "records_need_attention"})
        checkpoint("open_and_recruitment")
        discovery = reconcile(
            vacancies.jobs,
            "json" if input_path else "google_sheets",
            (lambda _: read_handoff(input_path))
            if input_path
            else (lambda report: queue_bundle(read_queue(settings), report)),
        ).model_dump(mode="json")
        if discovery["current_coverage_status"] != "complete":
            failures.append({"stage": "discovery", "status": discovery["current_coverage_status"]})
        checkpoint("discovery")
        if (
            settings.public_detail_recovery_enabled
            and bridge_worker == "hosted-chatgpt"
            and not bridge_receive_only
        ):
            from .public_detail_recovery import recover

            try:
                from .destination_recovery import selected_applications

                selected_sources = {
                    queue.repo.get(i).hiringcafe_id for i in selected_applications(queue)
                }
                public_detail_result = recover(
                    vacancies.jobs, directory, selected_ids=selected_sources
                )
                if public_detail_result["status"] == "provider_blocked":
                    failures.append(
                        {"stage": "public_detail_recovery", "reason": "provider_blocked"}
                    )
            except (QueueError, OSError, ValueError, DatabaseError) as exc:
                failures.append({"stage": "public_detail_recovery", "reason": type(exc).__name__})
        if (
            settings.employer_feed_recovery_enabled
            and bridge_worker == "hosted-chatgpt"
            and not bridge_receive_only
        ):
            from .employer_feed_recovery import batch

            try:
                employer_feed_result = batch(settings)
                if employer_feed_result["status"] == "provider_blocked":
                    failures.append(
                        {"stage": "employer_feed_recovery", "reason": "provider_blocked"}
                    )
            except (QueueError, OSError, ValueError, DatabaseError) as exc:
                failures.append({"stage": "employer_feed_recovery", "reason": type(exc).__name__})
        checkpoint("public_recovery")
        tracker = None
        sheet = settings.application_tracker_spreadsheet_id or settings.google_spreadsheet_id
        if sheet:
            try:
                rows = read_sheet_range(settings, sheet, "'Applications'!A1:M", formatted=True)
                records, skipped = parse_tracker(rows)
                tracker = import_evidence(repo, f"sheet:{sheet}:Applications", records)
                tracker["skipped"] = skipped
            except (OSError, ProviderError, QueueError, ValidationError) as exc:
                failures.append({"stage": "tracker", "reason": type(exc).__name__})
        else:
            failures.append({"stage": "tracker", "reason": "spreadsheet_not_configured"})
        checkpoint("tracker")
        eligible = [
            job.hiringcafe_id
            for job in vacancies.jobs.list_jobs()
            if job.availability != "closed" and job.processing_status != "excluded"
        ]
        before = {app.id for app in repo.list_applications()}
        enqueued, enqueue_conflicts = enqueue_discovered(queue, eligible)
        failures.extend(
            {
                "stage": "enqueue",
                "hiringcafe_id": identifier,
                "reason": "identity_conflict",
            }
            for identifier in enqueue_conflicts
        )
        staged = 0
        if read_response_tab:
            try:
                staged = stage_hosted_sheet(settings, directory)
            except (ProviderError, QueueError, OSError, ValueError, ValidationError) as exc:
                failures.append({"stage": "hosted_response_tab", "reason": type(exc).__name__})
        imports = process_inbox(settings, queue, directory)
        if any(result["status"] in {"rejected", "blocked", "error"} for result in imports):
            failures.append({"stage": "hosted_responses", "reason": "response_needs_attention"})
        # Bound attempts, not only successful scans. Respect the existing queue
        # ranking, and avoid inspection of protected or already submitted jobs.
        attempts = 0
        discovery_failed = discovery["current_coverage_status"] == "failed"
        if browser_budget:
            from .destination_recovery import consume_candidates, resolve_direct_candidates

            # Interest-driven link resolution is part of employer verification,
            # independent of optional full-description recovery and AI workers.
            if not bridge_receive_only:
                try:
                    direct = resolve_direct_candidates(queue, settings)
                    public_detail_result = (public_detail_result or {}) | {
                        "direct_employer_links": direct
                    }
                except (QueueError, OSError, ValueError, DatabaseError) as exc:
                    failures.append(
                        {"stage": "employer_link_resolution", "reason": type(exc).__name__}
                    )
            try:
                # Candidate interest and saved employer links remain valid when
                # an unrelated discovery provider is temporarily unavailable.
                due_inspections = inspection_queue(
                    queue, directory, discovery_failed=discovery_failed
                )
                # Existing due forms must progress even when new-link verification
                # continuously fills the browser budget.
                candidate_budget = max(0, browser_budget - bool(due_inspections))
                attempts, candidate_results = consume_candidates(
                    queue, settings, limit=candidate_budget
                )
                for result in candidate_results:
                    if result["status"] != "verified_handoff_staged":
                        failures.append(
                            {
                                "stage": "candidate_destination",
                                "application_id": result["application_id"],
                                "reason": result["status"],
                            }
                        )
            except (QueueError, OSError, ValueError) as exc:
                failures.append({"stage": "candidate_destination", "reason": type(exc).__name__})

            for view in inspection_queue(queue, directory, discovery_failed=discovery_failed):
                if attempts >= browser_budget:
                    break
                app, job = view["application"], view["vacancy"]
                if (
                    job is None
                    or app.state in STOP | SUBMISSION
                    or job.availability == "closed"
                    or app.history_status in {"previously_submitted", "submission_unverified"}
                    or "identity_collision" in view["issues"]
                    or "history_duplicate_review" in view["issues"]
                ):
                    continue
                try:
                    if inspection_target(queue, directory, app, job) is None:
                        continue
                    attempts += 1
                    scans += int(inspect_if_due(queue, directory, app, job))
                    queue.now = instant()
                except (QueueError, ProviderError, OSError, ValueError, ValidationError) as exc:
                    failures.append(
                        {
                            "stage": "vacancy_inspection",
                            "application_id": app.id,
                            "reason": type(exc).__name__,
                        }
                    )
        checkpoint("enqueue_inbox_and_inspection")
        review = []
        for view in queue.queue():
            app = view["application"]
            try:
                item, added, scanned = review_application(
                    settings,
                    queue,
                    directory,
                    app,
                    allow_browser=False,
                    refresh_quality=refresh_quality,
                    evidence=evidence,
                    source_checks_ok=(
                        discovery["current_coverage_status"] != "failed" and tracker is not None
                    ),
                )
                review.append(item)
                created += added
                scans += int(scanned)
            except (QueueError, ProviderError, OSError, ValidationError) as exc:
                failures.append(
                    {
                        "stage": "application_review",
                        "application_id": app.id,
                        "reason": type(exc).__name__,
                    }
                )
                review.append(
                    {
                        "application_id": app.id,
                        "blockers": ["review_failed"],
                        "ready_for_approval": False,
                        "next_action": "inspect_local_health",
                    }
                )
        checkpoint("application_review")
        if (
            bridge_worker == "hosted-chatgpt"
            and not bridge_receive_only
            and not evidence
        ):
            from .private_preparation import stage_batch

            try:
                preparation_batch = stage_batch(queue, settings, directory)
                created += preparation_batch["created"]
            except (QueueError, OSError, ValidationError) as exc:
                failures.append(
                    {"stage": "private_preparation_batch", "reason": type(exc).__name__}
                )
        checkpoint("preparation_selection")
        if bridge_worker:
            from ..integrations.google_bridge import connect_bridge
            from .bridge import sync_bridge

            try:
                with connect_bridge(settings) as client:
                    verified_feeds_available = (
                        discovery["current_coverage_status"] != "failed"
                        and tracker is not None
                    )
                    publish_pending = not bridge_receive_only and verified_feeds_available
                    preparation_only = not bridge_receive_only and not verified_feeds_available
                    handoff_begin = None
                    cv_begin = None
                    recovery_begin = None
                    # Feed failures must not strand already-authorized private CV
                    # preparation. That fallback is filtered to preparation requests
                    # inside sync_bridge; normal handoffs stay behind both feed checks.
                    publish_mode = (
                        publish_pending
                        if publish_pending
                        else "preparation_only"
                        if preparation_only
                        else False
                    )
                    if bridge_worker == "hosted-chatgpt" and publish_pending:
                        from . import cv_handoff, cv_recovery, suitability_handoff
                        from .restart_recovery import reconcile as reconcile_restart

                        cv_handoff.bounded(reconcile_restart, queue, settings, client)
                        if cv_recovery.active(settings):
                            recovery_begin = cv_handoff.bounded(
                                cv_recovery.advance, queue, settings, client
                            )
                        else:
                            cv_ids = cv_handoff.active_dispatches(settings)
                            cv_begin = [
                                cv_handoff.bounded(cv_handoff.begin, settings, client, did)
                                for did in cv_ids
                            ]
                        if (
                            recovery_begin is None and not cv_handoff.current(settings)
                        ) or suitability_handoff.current(settings):
                            handoff_begin = suitability_handoff.bounded(
                                suitability_handoff.begin, settings, client
                            )
                    bridge_result = sync_bridge(
                        queue, settings, client, bridge_worker, publish_pending=publish_mode
                    )
                    if recovery_begin is not None:
                        bridge_result["durable_cv_recovery"] = [
                            recovery_begin,
                            cv_handoff.bounded(cv_recovery.advance, queue, settings, client),
                        ]
                        safe_write(
                            directory / "cv-handoff" / "current.json",
                            cv_handoff.status_report(settings),
                        )
                    if cv_begin is not None:
                        bridge_result["durable_cv"] = [
                            *cv_begin,
                            *(
                                cv_handoff.bounded(
                                    cv_handoff.complete, queue, settings, client, did
                                )
                                for did in cv_ids
                            ),
                        ]
                        if not cv_ids:
                            bridge_result["durable_cv"].append(
                                cv_handoff.bounded(cv_handoff.complete, queue, settings, client)
                            )
                        else:
                            bridge_result["durable_cv"].append(
                                cv_handoff.bounded(cv_handoff.refresh, settings, client)
                            )
                        try:
                            safe_write(
                                directory / "cv-handoff" / "current.json",
                                cv_handoff.status_report(settings),
                            )
                        except (QueueError, OSError, ValueError, KeyError, TypeError) as exc:
                            bridge_result["durable_cv"].append(
                                {"status": "blocked", "reason": type(exc).__name__}
                            )
                    if handoff_begin is not None:
                        bridge_result["durable_suitability"] = [
                            handoff_begin,
                            suitability_handoff.bounded(
                                suitability_handoff.complete, queue, settings, client
                            ),
                        ]
                if any(
                    item.get("status") in {"blocked", "rejected", "review_required"}
                    for result in bridge_result.values()
                    for item in result
                ):
                    failures.append({"stage": "managed_bridge", "reason": "records_need_attention"})
            except (OSError, ProviderError, QueueError, ValueError) as exc:
                failures.append({"stage": "managed_bridge", "reason": type(exc).__name__})
    checkpoint("managed_bridge")
    counts = {
        "applications": len(review),
        "enqueued": len(enqueued - before),
        "requests_created": created,
        "browser_inspections": scans,
        "browser_attempts": attempts,
        "sheet_responses_staged": staged,
        "ready_for_approval": sum(bool(row.get("ready_for_approval")) for row in review),
        "stretch": sum(row.get("track") == "stretch" for row in review),
    }
    result = {
        "status": "degraded" if failures else "healthy",
        "started_at": started.isoformat(),
        "finished_at": instant().isoformat(),
        "counts": counts,
        "stage_seconds": timings,
        "discovery": discovery,
        "tracker": tracker,
        "hosted_responses": imports,
        "recruitment": recruitment,
        "managed_bridge": bridge_result,
        "private_preparation_batch": preparation_batch,
        "public_detail_recovery": public_detail_result,
        "employer_feed_recovery": employer_feed_result,
        "hosted_transport": (
            "managed_file_scoped_bridge"
            if bridge_worker
            else "approved_read_only_channels"
            if read_response_tab
            else "private_local_inbox"
        ),
        "issues": failures,
        "submissions": 0,
    }
    safe_write(
        directory / "review.json", {"generated_at": result["finished_at"], "applications": review}
    )
    safe_write(directory / "health.json", result)
    LOGGER.info("Orchestration %s: %s", result["status"], counts)
    return result


def advance_suitability_handoff(settings):
    """Advance one exact staged assessment using the sole runner's ownership."""
    from ..integrations.google_bridge import connect_bridge
    from . import cv_handoff, cv_recovery, suitability_handoff
    from .bridge import grant_hourly_claim, publish
    from .local_hq import writable_queue
    from .worker_claim import latest

    started = monotonic()
    if cv_recovery.active(settings) or cv_handoff.current(settings):
        return {"status": "deferred_for_active_cv"}
    path = suitability_handoff.current(settings)
    if path is None:
        return {"status": "no_handoff"}
    value = suitability_handoff.validate_handoff(read_json(path), path.stem)
    with connect_bridge(settings) as client:
        beginning = suitability_handoff.begin(settings, client)
        if beginning["status"] == "review_required":
            return beginning
        with writable_queue(settings, vacancy_writes=True) as queue:
            rid = value["request_id"]
            if request_status(queue.repo, rid) == "pending":
                request, dispatch, status = latest(queue, rid)
                if dispatch["id"] != value["dispatch_id"]:
                    raise QueueError("Exact handoff fence changed")
                granted = grant_hourly_claim(
                    queue, settings, client, request, "hosted-chatgpt", dispatch
                )
                if granted or (status == "reserved" and dispatch.get("claim_nonce")):
                    publish(queue, settings, client, request, "hosted-chatgpt", hourly=True)
            result = suitability_handoff.complete(queue, settings, client)
    LOGGER.info(
        "Targeted suitability handoff %s in %.3fs (begin=%s)",
        result["status"],
        monotonic() - started,
        beginning["status"],
    )
    return result


def current_cv_handoff(settings, dispatch_id=None):
    """Fall back to normal reconciliation if CV ownership cannot be read safely."""
    from . import cv_handoff, cv_recovery

    try:
        if cv_recovery.active(settings):
            return None
        first = cv_handoff.current(settings)
        if dispatch_id is None:
            return first
        if first and dispatch_id in cv_handoff.active_dispatches(settings):
            return dispatch_id
        return None
    except (QueueError, OSError, ValueError, TypeError, KeyError):
        return None


def cv_handoff_wake(settings, previous):
    """Use a targeted CV pass only for changes to that exact dispatch's wake files."""
    did = current_cv_handoff(settings) if previous is not None else None
    if not did:
        return None
    before = {entry[0]: entry[1:] for entry in previous}
    after = {
        entry[0]: entry[1:] for entry in bridge_wake_signature(settings.orchestration_directory)
    }
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    if not changed:
        return None
    candidates = {name.split("-", 1)[0] for name in changed}
    if len(candidates) != 1:
        return None
    exact = candidates.pop()
    if not changed <= {f"{exact}-claim.json", f"{exact}-response.json"}:
        return None
    return current_cv_handoff(settings, exact)


def assess_registered_cv(settings, queue, request_id):
    """Assess only the exact newly registered version; never infer evidence review."""
    row = queue.repo.db.execute(
        "SELECT payload FROM orchestration_requests WHERE request_id=?", (request_id,)
    ).fetchone()
    if not row or request_status(queue.repo, request_id) != "completed":
        raise QueueError("CV preparation is not registered")
    request = OrchestrationRequest.model_validate_json(row[0])
    app = queue.repo.get(request.application_id)
    if (
        request.kind != "preparation"
        or app.materials_version != request.payload["expected_version"] + 1
        or app.hiringcafe_id != request.hiringcafe_id
    ):
        raise QueueError("Registered CV version changed")
    if app.state in STOP | SUBMISSION:
        return "inactive"
    job = queue.view(app)["vacancy"]
    if job is None or job.availability == "closed":
        return "inactive"
    quality = quality_status(queue, app)
    reviewed = durable_evidence_review(settings, queue, app)
    if quality["outcome"] == "not_assessed" or (
        quality["outcome"] == "needs_review" and reviewed
    ):
        quality = evaluate_quality(
            queue, settings, app.id, app.materials_version, evidence_reviewed=reviewed
        )
    return quality["outcome"]


def advance_cv_handoff(settings, dispatch_id):
    """Advance one staged CV inside the existing sole runner without a broad cycle."""
    from ..integrations.google_bridge import connect_bridge
    from . import cv_handoff, cv_recovery
    from .bridge import grant_hourly_claim, publish, pull
    from .local_hq import writable_queue
    from .worker_claim import latest

    started = monotonic()
    if cv_recovery.active(settings) or dispatch_id not in cv_handoff.active_dispatches(settings):
        return {"status": "cv_handoff_changed"}
    cached = cv_handoff.load_context(settings, dispatch_id)
    rid = cached["context"]["offer"]["request_id"]
    with connect_bridge(settings) as client:
        beginning = cv_handoff.begin(settings, client, dispatch_id)
        if beginning["status"] in {"blocked", "review_required", "no_cv_handoff"}:
            cv_handoff.bounded(cv_handoff.refresh, settings, client)
            safe_write(
                settings.orchestration_directory / "cv-handoff" / "current.json",
                cv_handoff.status_report(settings),
            )
            return beginning
        with writable_queue(settings) as queue:
            if request_status(queue.repo, rid) == "pending":
                request, dispatch, status = latest(queue, rid)
                if dispatch["id"] != dispatch_id or request.kind != "preparation":
                    raise QueueError("Exact CV handoff fence changed")
                if not dispatch.get("claim_nonce"):
                    granted = grant_hourly_claim(
                        queue, settings, client, request, "hosted-chatgpt", dispatch
                    )
                else:
                    granted = False
                if granted or (status == "reserved" and dispatch.get("claim_nonce")):
                    publish(queue, settings, client, request, "hosted-chatgpt", hourly=True)
                _, dispatch, status = latest(queue, rid)
                if dispatch["id"] != dispatch_id:
                    raise QueueError("Exact CV handoff fence changed")
                if not dispatch.get("claim_nonce") or status != "published":
                    cv_handoff.bounded(cv_handoff.refresh, settings, client)
                    safe_write(
                        settings.orchestration_directory / "cv-handoff" / "current.json",
                        cv_handoff.status_report(settings),
                    )
                    return {"status": "awaiting_cv_grant", "dispatch_id": dispatch_id}
            result = cv_handoff.complete(queue, settings, client, dispatch_id)
            if result["status"] in {"published", "awaiting_cv_registration"}:
                # The normal validator/importer remains the only registration path.
                pull(queue, settings, client, dispatch_ids={dispatch_id})
                result = cv_handoff.complete(queue, settings, client, dispatch_id)
            if result["status"] == "registered":
                result = result | {"quality": assess_registered_cv(settings, queue, rid)}
        # Preflight the next eligible CV without waiting for the 15-minute broad pass.
        cv_handoff.bounded(cv_handoff.refresh, settings, client)
    safe_write(
        settings.orchestration_directory / "cv-handoff" / "current.json",
        cv_handoff.status_report(settings),
    )
    LOGGER.info(
        "Targeted CV handoff %s in %.3fs (begin=%s)",
        result["status"],
        monotonic() - started,
        beginning["status"],
    )
    return result


def recruitment_inbox_signature(directory):
    """Detect atomically staged metadata without opening or reading message bodies."""
    entries = []
    for path in sorted((directory / "recruitment-inbox").glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            entries.append((path.name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            continue
    return tuple(entries)


def suitability_inbox_signature(directory):
    """Observe staged filenames only; payloads remain private."""
    entries = []
    for path in sorted((directory / "suitability-handoff" / "inbox").glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            entries.append((path.name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            continue
    return tuple(entries)


def bridge_wake_signature(directory):
    """Metadata-only signal for ordinary CV and screening claims/responses."""
    entries = []
    for path in sorted((directory / "worker-bridge-wake").glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            entries.append((path.name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            continue
    return tuple(entries)



def scoped_bridge_wake(settings, previous):
    """Classify an entire changed wake batch; unknown/mixed hints use full reconciliation."""
    if previous is None:
        return None
    directory = settings.orchestration_directory
    before = {row[0]: row[1:] for row in previous}
    after = {row[0]: row[1:] for row in bridge_wake_signature(directory)}
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    if not changed:
        return None
    values = []
    for name in changed:
        path = directory / "worker-bridge-wake" / name
        if not path.is_file() or path.is_symlink():
            return None
        try:
            value = read_json(path)
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        if (
            name.startswith(("candidate-action", "candidate-interest-"))
            and type(value.get("application_id")) is int and value["application_id"] > 0
        ):
            values.append(("candidate", value["application_id"]))
        elif (
            value.get("kind") in {"claim", "response"}
            and isinstance(value.get("request_id"), str)
            and isinstance(value.get("dispatch_id"), str)
            and re_digest(value.get("request_id", ""))
            and re_digest(value.get("dispatch_id", ""))
            and name == f"{value['dispatch_id']}-{value['kind']}.json"
        ):
            values.append(("worker", value))
        else:
            return None
    if len({kind for kind, _ in values}) != 1:
        return None
    kind = values[0][0]
    return kind, [value for _, value in values]


def publish_candidate_action_request(queue, settings, client, request):
    from .bridge import publish

    if request.kind == "screening":
        # Candidate answers can change the employer form while an older
        # screening envelope is still pending. Treat that envelope as
        # stale per-request work; it must not fail the sole runner or
        # prevent publication of a fresh request for this application.
        from .screening_evidence import validate_screening_context

        try:
            validate_screening_context(queue, settings, request)
        except QueueError:
            return "stale_or_blocked_screening_context"
    publish(queue, settings, client, request, "hosted-chatgpt", hourly=True)
    return "published"


def advance_candidate_actions(settings, application_ids):
    """Advance saved candidate changes without rediscovery, tracker sync or unrelated claims."""
    from ..integrations.google_bridge import connect_bridge
    from .local_hq import active_claim, writable_queue
    from .private_preparation import stage_batch

    started = monotonic()
    identifiers = set(application_ids)
    results, requests = [], set()
    with writable_queue(settings) as queue:
        for app_id in sorted(identifiers):
            app = queue.repo.get(app_id)
            job = queue.view(app)["vacancy"]
            if not job or not employer_allowed(job.employer) or active_claim(queue, app_id):
                results.append({"application_id": app_id, "status": "worker_or_scope_pending"})
                continue
            try:
                row, _, _ = review_application(
                    settings, queue, settings.orchestration_directory, app,
                    allow_browser=False, refresh_quality=False, evidence=[],
                    source_checks_ok=True,
                )
                requests.update(
                    item["request_id"] for item in row["hosted_requests"].values()
                    if item["status"] == "pending"
                )
                results.append({
                    "application_id": app_id, "status": row["next_action"],
                    "ready_for_approval": row["ready_for_approval"],
                })
            except (QueueError, ValueError, OSError) as exc:
                results.append({"application_id": app_id, "status": type(exc).__name__})
        batch = stage_batch(
            queue, settings, settings.orchestration_directory, application_ids=identifiers
        )
        requests.update(item["request_id"] for item in batch["applications"])
        if requests:
            with connect_bridge(settings) as client:
                for rid in sorted(requests):
                    raw = queue.repo.db.execute(
                        "SELECT payload FROM orchestration_requests WHERE request_id=?", (rid,)
                    ).fetchone()
                    request = OrchestrationRequest.model_validate_json(raw[0])
                    if request.kind != "tracker_update":
                        publish_candidate_action_request(queue, settings, client, request)
                from . import cv_handoff

                cv_handoff.bounded(cv_handoff.refresh, settings, client)
                snapshot = cv_handoff.bounded(cv_handoff.status_report, settings)
                if snapshot["status"] != "blocked":
                    safe_write(
                        settings.orchestration_directory / "cv-handoff" / "current.json",
                        snapshot,
                    )
    result = {
        "status": "candidate_actions_processed", "applications": results,
        "requests": len(requests), "elapsed_seconds": round(monotonic() - started, 3),
        "submissions": 0,
    }
    safe_write(settings.orchestration_directory / "candidate-actions" / "latest.json", result)
    LOGGER.info("Targeted candidate actions in %.3fs", monotonic() - started)
    return result


def advance_worker_signals(settings, signals):
    """Handle exact ordinary claim/response IDs through the sole writer and normal validators."""
    from ..integrations.google_bridge import connect_bridge
    from . import cv_handoff
    from .bridge import grant_hourly_claim, publish, pull
    from .local_hq import writable_queue
    from .worker_claim import latest

    started = monotonic()
    results = []
    ordinary = []
    advanced = set()
    for signal in signals:
        did = signal["dispatch_id"]
        if cv_handoff.path(settings, did, "plans").is_file():
            if did not in advanced:
                results.append({
                    "dispatch_id": did,
                    **cv_handoff.bounded(advance_cv_handoff, settings, did),
                })
                advanced.add(did)
        else:
            ordinary.append(signal)
    affected = set()
    if ordinary:
        with (
            writable_queue(settings, vacancy_writes=True) as queue,
            connect_bridge(settings) as client,
        ):
            response_ids = set()
            preparation_requests = set()
            for signal in ordinary:
                rid, did = signal["request_id"], signal["dispatch_id"]
                if request_status(queue.repo, rid) != "pending":
                    continue
                request, dispatch, status = latest(queue, rid)
                if dispatch["id"] != did:
                    continue
                if signal["kind"] == "claim":
                    granted = grant_hourly_claim(
                        queue, settings, client, request, "hosted-chatgpt", dispatch
                    )
                    if granted or (status == "reserved" and dispatch.get("claim_nonce")):
                        publish(queue, settings, client, request, "hosted-chatgpt", hourly=True)
                    results.append({"dispatch_id": did, "status": "claim_checked"})
                else:
                    response_ids.add(did)
                    affected.add(request.application_id)
                    if request.kind == "preparation":
                        preparation_requests.add(rid)
            if response_ids:
                results.extend(pull(queue, settings, client, dispatch_ids=response_ids))
                for rid in preparation_requests:
                    if request_status(queue.repo, rid) == "completed":
                        assess_registered_cv(settings, queue, rid)
    continuation = advance_candidate_actions(settings, affected) if affected else None
    result = {
        "status": "worker_signals_processed", "results": results,
        "continuation": continuation,
        "elapsed_seconds": round(monotonic() - started, 3), "submissions": 0,
    }
    safe_write(settings.orchestration_directory / "worker-signals" / "latest.json", result)
    LOGGER.info("Targeted worker signals in %.3fs", monotonic() - started)
    return result

def wait_for_cycle(
    directory, stop_request, seconds, inbox_before, handoff_before=None, bridge_before=None
):
    """Wake the existing sole writer on a new durable local handoff."""
    deadline = monotonic() + seconds
    while monotonic() < deadline and not stop_request.exists():
        if recruitment_inbox_signature(directory) != inbox_before:
            return "recruitment_inbox_changed"
        if handoff_before is not None and suitability_inbox_signature(directory) != handoff_before:
            return "suitability_handoff_changed"
        if bridge_before is not None and bridge_wake_signature(directory) != bridge_before:
            return "worker_bridge_changed"
        sleep(min(1.0, max(0.0, deadline - monotonic())))
    return "stop_requested" if stop_request.exists() else "interval_elapsed"


def run(settings, args, emit):
    directory = settings.orchestration_directory
    stop_request = directory / "stop.request"
    if args.command == "orchestration-stop":
        safe_write(stop_request, {"requested_at": instant().isoformat()})
        emit({"status": "stop_requested"})
        return 0
    if args.command == "orchestration-schema":
        emit(schema_report())
        return 0
    if args.command in {"orchestration-health", "orchestration-review"}:
        name = "health.json" if args.command.endswith("health") else "review.json"
        path = directory / name
        emit(read_json(path) if path.is_file() else {"status": "never_run"})
        return 0
    with runner_lock(directory):
        handler = RotatingFileHandler(
            directory / "runner.log", maxBytes=512_000, backupCount=3, encoding="utf-8"
        )
        root = logging.getLogger()
        if root.handlers:
            handler.setFormatter(root.handlers[0].formatter)
        root.addHandler(handler)
        try:
            wake = "interval_elapsed"
            reconcile_due = monotonic()
            bridge_before = None
            cv_retries = {}  # exact dispatch -> (attempts, next eligible monotonic time)
            while True:
                targeted = (
                    wake == "suitability_handoff_changed"
                    and monotonic() < reconcile_due
                    and getattr(args, "bridge_worker", None) == "hosted-chatgpt"
                    and not getattr(args, "bridge_receive_only", False)
                )
                targeted_cv = None
                if (
                    monotonic() < reconcile_due
                    and getattr(args, "bridge_worker", None) == "hosted-chatgpt"
                    and not getattr(args, "bridge_receive_only", False)
                ):
                    if wake == "worker_bridge_changed":
                        targeted_cv = cv_handoff_wake(settings, bridge_before)
                    elif wake == "cv_handoff_retry":
                        for did, (_, due) in sorted(
                            cv_retries.items(), key=lambda item: item[1][1]
                        ):
                            if current_cv_handoff(settings, did) != did:
                                cv_retries.pop(did, None)
                            elif due <= monotonic():
                                targeted_cv = did
                                break
                retry = cv_retries.get(targeted_cv)
                retry_wait = bool(retry and monotonic() < retry[1])
                scoped = (
                    scoped_bridge_wake(settings, bridge_before)
                    if wake == "worker_bridge_changed" and not targeted_cv
                    and monotonic() < reconcile_due
                    and getattr(args, "bridge_worker", None) == "hosted-chatgpt"
                    and not getattr(args, "bridge_receive_only", False)
                    else None
                )
                inbox_before = recruitment_inbox_signature(directory)
                handoff_before = suitability_inbox_signature(directory)
                bridge_before = bridge_wake_signature(directory)
                try:
                    result = (
                        {"status": "awaiting_cv_retry"}
                        if retry_wait
                        else advance_cv_handoff(settings, targeted_cv)
                        if targeted_cv
                        else advance_suitability_handoff(settings)
                        if targeted
                        else advance_candidate_actions(settings, scoped[1])
                        if scoped and scoped[0] == "candidate"
                        else advance_worker_signals(settings, scoped[1])
                        if scoped
                        else cycle(
                            settings,
                            directory,
                            input_path=args.input,
                            read_response_tab=args.read_response_tab,
                            browser_budget=args.browser_budget,
                            refresh_quality=args.refresh_quality,
                            evidence=args.evidence,
                            bridge_worker=getattr(args, "bridge_worker", None),
                            bridge_receive_only=getattr(args, "bridge_receive_only", False),
                        )
                    )
                    if not targeted and not targeted_cv and not scoped:
                        reconcile_due = monotonic() + settings.orchestration_poll_seconds
                except (QueueError, ProviderError, OSError, ValueError, DatabaseError) as exc:
                    result = {
                        "status": "failed",
                        "finished_at": instant().isoformat(),
                        "issues": [{"stage": "cycle", "reason": type(exc).__name__}],
                        "submissions": 0,
                    }
                    safe_write(directory / "health.json", result)
                    # Keep candidate data and provider exception messages out of
                    # logs, while retaining enough location data to diagnose failures.
                    frames = []
                    trace = exc.__traceback__
                    while trace:
                        code = trace.tb_frame.f_code
                        frames.append(f"{Path(code.co_filename).name}:{trace.tb_lineno}:{code.co_name}")
                        trace = trace.tb_next
                    LOGGER.error(
                        "Orchestration failed: %s code=%s path=%s",
                        type(exc).__name__,
                        getattr(exc, "sqlite_errorname", "unavailable"),
                        " > ".join(frames),
                    )
                if targeted_cv and not retry_wait:
                    if result["status"] in {
                        "awaiting_cv_grant", "awaiting_cv_registration", "published", "failed"
                    }:
                        attempts = retry[0] + 1 if retry else 1
                        # Two retries only; own claim wakes cannot create a hot loop.
                        retry_at = (
                            monotonic() + (10, 20)[attempts - 1]
                            if attempts <= 2 else reconcile_due
                        )
                        cv_retries[targeted_cv] = (attempts, retry_at)
                    else:
                        cv_retries.pop(targeted_cv, None)
                elif not targeted_cv and not targeted and not scoped:
                    cv_retries.clear()
                if not args.watch:
                    emit(result)
                    return {"healthy": 0, "failed": 1, "degraded": 2}[result["status"]]
                wait_until = min([reconcile_due, *(due for _, due in cv_retries.values())])
                wake = wait_for_cycle(
                    directory,
                    stop_request,
                    max(0, wait_until - monotonic()),
                    inbox_before,
                    handoff_before,
                    bridge_before,
                )
                if wake == "interval_elapsed" and cv_retries and monotonic() < reconcile_due:
                    wake = "cv_handoff_retry"
                if wake in {
                    "recruitment_inbox_changed",
                    "suitability_handoff_changed",
                    "worker_bridge_changed",
                }:
                    LOGGER.info("Local inbox changed; waking sole orchestration runner: %s", wake)
                if stop_request.exists():
                    stop_request.unlink()
                    safe_write(
                        directory / "runner-state.json",
                        {
                            "status": "stopped",
                            "at": instant().isoformat(),
                        },
                    )
                    return 0
        except KeyboardInterrupt:
            safe_write(
                directory / "runner-state.json",
                {"status": "interrupted", "at": instant().isoformat()},
            )
            return 130
        finally:
            root.removeHandler(handler)
            handler.close()
