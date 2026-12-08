"""Read-only, plain-language workflow metadata for the next HQ frontend."""

import json
from datetime import UTC, datetime

from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services.bridge import dispatch_state, queued_request_expiry
from hiringcafe_autoapply.services.orchestration import request_status
from hiringcafe_autoapply.storage.application_repository import ApplicationRepository


def preparation_states(db, timestamp, eligible_ids, *, confirm_worker_claim=False):
    """Use actual local requests and their latest fences, never Sheet projections."""
    repo = ApplicationRepository(db)
    states = {}
    for (payload,) in db.execute(
        "SELECT payload FROM orchestration_requests "
        "WHERE json_extract(payload,'$.kind')='preparation' "
        "AND json_extract(payload,'$.application_id') IN (SELECT value FROM json_each(?)) "
        "ORDER BY rowid",
        (json.dumps(sorted(eligible_ids)),),
    ):
        request = OrchestrationRequest.model_validate_json(payload)
        status = request_status(repo, request.request_id)
        if status == "superseded":
            continue
        if status == "pending":
            latest = db.execute(
                "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
                "ORDER BY fence DESC LIMIT 1",
                (request.request_id,),
            ).fetchone()
            if latest is None:
                status = "queued" if timestamp < queued_request_expiry(request) else "expired"
            else:
                dispatch = json.loads(latest[0])
                status = dispatch_state(request, dispatch, latest[1], timestamp)
                if (
                    confirm_worker_claim
                    and status == "awaiting_worker"
                    and (dispatch.get("version") != 2 or not dispatch.get("claim_nonce"))
                ):
                    status = "worker_unverified"
        states[request.application_id] = status
    return states


def workflow_for(app, preparation, materials_version, policy_allows):
    """Display labels only: no authorisation, transition, or command execution."""
    state = app.get("state")
    issues = app.get("issues") or []
    if app.get("protected"):
        return {"group": "history", "status": "Protected", "next_action": "none"}
    if state in {"submitted", "closed", "withdrawn"}:
        return {
            "group": "history",
            "status": state.replace("_", " ").title(),
            "next_action": "none",
        }
    if state in {"submission_in_progress", "submission_unverified", "failed"}:
        return {
            "group": "attention",
            "status": "Submission needs review",
            "next_action": "review_history",
        }
    if state == "approved_for_submission":
        return {
            "group": "attention",
            "status": "Approval recorded",
            "next_action": "review_application",
        }
    if preparation in {"expired", "review_required", "retry_exhausted", "blocked", "error"}:
        return {
            "group": "attention",
            "status": "Preparation needs review",
            "next_action": "inspect",
        }
    if issues:
        if "vacancy_unknown" in issues:
            label = "Availability unverified"
        elif "vacancy_closed" in issues:
            label = "Vacancy closed"
        else:
            label = "Eligibility or application details need review"
        return {"group": "attention", "status": label, "next_action": "inspect"}
    if preparation in {"queued", "awaiting_claim", "awaiting_worker", "backoff"}:
        label = {
            "queued": "CV request queued",
            "awaiting_claim": "CV not yet tailored; waiting for AI worker",
            "awaiting_worker": "AI tailoring and verification in progress",
            "backoff": "Waiting to retry preparation",
        }[preparation]
        return {"group": "preparing", "status": label, "next_action": "none"}
    if state == "needs_input":
        return {"group": "attention", "status": "Your input is needed", "next_action": "inspect"}
    if materials_version is not None:
        return {
            "group": "attention",
            "status": "CV registered; review checks",
            "next_action": "quality",
        }
    if preparation == "completed":
        return {
            "group": "attention",
            "status": "Preparation result needs reconciliation",
            "next_action": "inspect",
        }
    if state == "assessment_required":
        return {"group": "new", "status": "Assessment pending", "next_action": "inspect"}
    if state == "preparing_materials":
        return {
            "group": "preparing",
            "status": "Preparation status needs checking",
            "next_action": "inspect",
        }
    if state != "queued":
        return {
            "group": "attention",
            "status": "Application status needs review",
            "next_action": "inspect",
        }
    if not policy_allows:
        return {
            "group": "new",
            "status": "Preparation permission required",
            "next_action": "review_policy",
        }
    return {"group": "new", "status": "Review opportunity", "next_action": "inspect"}


def workflow_projection(db, applications, policy_ids=(), timestamp=None):
    """Small metadata-only result; exclude protected employers from workflow details."""
    timestamp = timestamp or datetime.now(UTC)
    eligible_ids = {app["id"] for app in applications if not app.get("protected")}
    # No payloads or candidate information are included in the returned projection.
    versions = {
        app_id: json.loads(record).get("materials_version")
        for app_id, record in db.execute(
            "SELECT id,record FROM applications WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(eligible_ids)),),
        )
    }
    preparation = preparation_states(db, timestamp, eligible_ids)
    allowed = set(policy_ids)
    return {
        str(app["id"]): {
            **workflow_for(
                app, preparation.get(app["id"]), versions.get(app["id"]), app["id"] in allowed
            ),
            **(
                {"preparation_state": preparation.get(app["id"])}
                if not app.get("protected")
                else {}
            ),
        }
        for app in applications
    }
