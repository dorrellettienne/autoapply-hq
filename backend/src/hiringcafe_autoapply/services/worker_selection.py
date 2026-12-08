"""Read-only selection of currently eligible hosted worker offers."""

import argparse
import json
from collections import Counter
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta

from ..config import Settings
from ..models.application import State, fingerprint
from ..models.orchestration import OrchestrationRequest
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_browser import latest_observation, screening_questions
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_queue import STOP, SUBMISSION, ApplicationQueue
from .bridge import (
    candidate_evidence_policy,
    candidate_evidence_policy_application_ids,
    dispatch_state,
    policy_for,
    worker_request_priority,
)
from .freshness import rank as freshness_rank
from .hq import protected
from .native_cv import get_native
from .orchestration import request_status, screening_scope, vacancy_payload
from .vacancy_content import description_has_role_content


def eligibility(
    queue, settings, request, dispatch, worker, timestamp, *, candidate_application_ids=None
):
    if dispatch_state(request, dispatch, "published", timestamp) != "awaiting_claim":
        return "not_claimable"
    if dispatch.get("worker") != worker or dispatch.get("version") != 2:
        return "wrong_worker_or_protocol"
    app = queue.repo.get(request.application_id)
    view = queue.view(app)
    job = view["vacancy"]
    if job is None or job.hiringcafe_id != request.hiringcafe_id:
        return "vacancy_identity_unavailable"
    if protected(job.employer):
        return "protected_employer"
    if app.state in STOP | SUBMISSION | {State.APPROVED} or job.availability == "closed":
        return "inactive_application"
    if "identity_collision" in view["issues"] or "history_duplicate_review" in view["issues"]:
        return "duplicate_review"
    if app.history_status in {"previously_submitted", "submission_unverified"}:
        return "submission_history_blocked"
    if request.kind == "suitability":
        if view["effective_score"] is not None:
            return "assessment_already_current"
        current_vacancy = vacancy_payload(job)
        if request.payload.get("vacancy_fingerprint") != fingerprint(current_vacancy):
            return "stale_vacancy"
        if not description_has_role_content(
            current_vacancy.get("description")
        ) or not current_vacancy.get("hiringcafe_url"):
            return "suitability_description_missing"
        if candidate_application_ids is None:
            try:
                candidate_evidence_policy(queue, settings, app.id, timestamp)
            except QueueError:
                return "suitability_evidence_policy_blocked"
        elif app.id not in candidate_application_ids:
            return "suitability_evidence_policy_blocked"
    elif request.kind == "screening":
        if view["issues"] or not view.get("employer_availability"):
            return "eligibility_unverified"
        # A form fingerprint alone cannot establish that the role context is current.
        context = request.payload.get("vacancy")
        current = vacancy_payload(job)
        if not isinstance(context, dict) or (
            {k: v for k, v in context.items() if k != "hiringcafe_url"}
            != {k: v for k, v in current.items() if k != "hiringcafe_url"}
        ):
            return "stale_screening_vacancy"
        observation = latest_observation(queue.repo, app.id)
        if not observation or observation["fingerprint"] != request.payload.get(
            "browser_fingerprint"
        ):
            return "stale_screening"
        current_ids = {q["id"] for q in screening_questions(observation)}
        requested_ids = {q["id"] for q in request.payload.get("questions", [])}
        if not requested_ids or not requested_ids <= current_ids:
            return "stale_screening"
        if request.payload.get("screening_evidence_version") != 1:
            return "screening_evidence_missing"
        from .screening_evidence import validate_screening_context

        try:
            validate_screening_context(queue, settings, request, timestamp)
        except QueueError as exc:
            return str(exc)
    elif request.kind == "preparation":
        expected = request.payload["expected_version"]
        if (app.materials_version or 0) != expected:
            return "materials_version_changed"
        try:
            if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
                return "policy_changed"
            native = get_native(queue.repo, app.id, expected + 1)
        except QueueError:
            return "preparation_policy_or_copy_blocked"
        copy = native.get("copy")
        if (
            not copy
            or copy.get("document_id") == settings.google_cv_document_id
            or native.get("source_request_id") != request.payload["preparation"]["request_id"]
        ):
            return "bound_copy_unverified"
    else:
        return "unsupported_request"
    return None


def select_offers(queue, settings, worker, timestamp, include_blocked_preparation=False):
    db = queue.repo.db
    excluded = Counter()
    offers = []
    # Keep completed equivalent screens and in-flight claims from allowing a
    # second worker to process the same context. Do not retire any old rows.
    seen_screening = set()
    evidence_policy_checked = False
    evidence_application_ids = frozenset()
    for (payload,) in db.execute("SELECT payload FROM orchestration_requests ORDER BY rowid"):
        prior = OrchestrationRequest.model_validate_json(payload)
        if prior.kind != "screening" or not (scope := screening_scope(prior.payload)):
            continue
        status = request_status(queue.repo, prior.request_id)
        row = db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1",
            (prior.request_id,),
        ).fetchone()
        active = False
        if row and status == "pending":
            dispatch = json.loads(row[0])
            active = (
                row[1] in {"published", "reserved"}
                and bool(dispatch.get("claim_nonce"))
                and timestamp < datetime.fromisoformat(dispatch["lease_expires_at"])
            )
        if status == "completed" or active:
            seen_screening.add((prior.application_id, prior.hiringcafe_id, scope))
    for (payload,) in db.execute("SELECT payload FROM orchestration_requests ORDER BY rowid"):
        request = OrchestrationRequest.model_validate_json(payload)
        if request.kind == "tracker_update" or "typed_recovery" in request.payload:
            continue
        if request_status(queue.repo, request.request_id) != "pending":
            excluded["response_or_retirement_recorded"] += 1
            continue
        latest = db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1",
            (request.request_id,),
        ).fetchone()
        if not latest or latest[1] != "published":
            excluded["not_published"] += 1
            continue
        dispatch = json.loads(latest[0])
        if request.kind == "suitability" and not evidence_policy_checked:
            evidence_policy_checked = True
            try:
                evidence_application_ids = candidate_evidence_policy_application_ids(
                    queue, settings, timestamp
                )
            except QueueError:
                evidence_application_ids = frozenset()
        reason = eligibility(
            queue,
            settings,
            request,
            dispatch,
            worker,
            timestamp,
            candidate_application_ids=(
                evidence_application_ids if request.kind == "suitability" else None
            ),
        )
        if reason:
            excluded[reason] += 1
            continue
        if request.kind == "preparation" and not include_blocked_preparation:
            from .cv_handoff import path, read_optional

            directory = getattr(settings, "orchestration_directory", None)
            receipt = (
                read_optional(path(settings, dispatch["id"], "receipts")) if directory else None
            )
            if receipt and receipt.get("status") == "review_required":
                excluded["preparation_recovery_required"] += 1
                continue
        if request.kind == "screening" and (scope := screening_scope(request.payload)):
            key = (request.application_id, request.hiringcafe_id, scope)
            if key in seen_screening:
                excluded["equivalent_screening_request"] += 1
                continue
            seen_screening.add(key)
        app = queue.repo.get(request.application_id)
        view = queue.view(app)
        score = view["effective_score"]
        key = (
            worker_request_priority(request)[0],
            freshness_rank(view["vacancy"], timestamp),
            -(app.manual_priority or 0),
            -(score if score is not None else -1),
            request.created_at,
            request.request_id,
        )
        offers.append(
            (
                key,
                {
                    "application_id": app.id,
                    "kind": request.kind,
                    "request_id": request.request_id,
                    "request_fingerprint": request.request_fingerprint,
                    "dispatch_id": dispatch["id"],
                    "fence": dispatch["fence"],
                    "sheet_row": dispatch["row"],
                    "expires_at": dispatch["expires_at"],
                },
            )
        )
    offers.sort(key=lambda item: item[0])
    return {
        "as_of": timestamp.isoformat(),
        "worker": worker,
        "eligible_count": len(offers),
        "excluded": dict(excluded),
        "offers": [offer for _, offer in offers],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", default="hosted-chatgpt")
    args = parser.parse_args()
    settings = Settings()
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(closing(read_only(settings.application_database_path)))
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidate = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidate),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        print(json.dumps(select_offers(queue, settings, args.worker, datetime.now(UTC))))


if __name__ == "__main__":
    main()
