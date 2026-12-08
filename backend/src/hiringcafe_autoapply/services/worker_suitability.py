"""Minimal private suitability workflow; the AI supplies the judgement, not Python."""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..integrations.google_bridge import connect_bridge
from ..models.application import fingerprint
from ..models.orchestration import OrchestrationResponse, SuitabilityResponse
from ..storage.application_repository import QueueError
from .bridge import candidate_evidence_policy
from .orchestration import read_json
from .screening_evidence import evidence_projection
from .vacancy_content import description_has_role_content
from .worker_claim import check_offer, latest, open_queue, verify_grant
from .worker_publish import publish


def assessment_context(queue, settings, request, dispatch, stamp):
    if request.kind != "suitability":
        raise QueueError("Expected suitability request")
    vacancy = request.payload.get("vacancy")
    if not isinstance(vacancy, dict) or not (
        description_has_role_content(vacancy.get("description")) and vacancy.get("hiringcafe_url")
    ):
        raise QueueError("Full vacancy description and board link required")
    if fingerprint(vacancy) != request.payload.get("vacancy_fingerprint"):
        raise QueueError("Vacancy fingerprint differs")
    row, policy = candidate_evidence_policy(queue, settings, request.application_id, stamp)
    evidence = evidence_projection(queue.candidates, policy.evidence_ids)
    if not evidence:
        raise QueueError("No authorised career evidence")
    context = {
        "request_id": request.request_id,
        "dispatch_id": dispatch["id"],
        "application_id": request.application_id,
        "vacancy": vacancy,
        "vacancy_fingerprint": request.payload["vacancy_fingerprint"],
        "policy_id": row[0],
        "evidence": evidence,
        "salary_floor_gbp": queue.candidates.salary_floor,
    }
    return context | {"context_fingerprint": fingerprint(context)}


def preflight(settings, client):
    offer = check_offer(settings, client, suitability_only=True)
    with open_queue(settings) as queue:
        request, dispatch, status = latest(queue, offer["request_id"])
        if status != "published" or dispatch["id"] != offer["dispatch_id"]:
            raise QueueError("Offer changed during context retrieval")
        context = assessment_context(queue, settings, request, dispatch, datetime.now(UTC))
    return {"status": "verified_assessment_context", "offer": offer, "context": context}


def seal(request, context, draft, stamp):
    # The AI must supply actual role-specific judgement; no default score.
    if set(draft) != {"context_fingerprint", "score", "skills_gaps"}:
        raise QueueError("Expected exact assessment draft fields")
    if draft["context_fingerprint"] != context["context_fingerprint"]:
        raise QueueError("Assessment context changed")
    result = SuitabilityResponse.model_validate(
        {
            "vacancy_fingerprint": context["vacancy_fingerprint"],
            "score": draft["score"],
            "skills_gaps": draft["skills_gaps"],
        }
    )
    body = {
        "version": 1,
        "request_id": request.request_id,
        "request_fingerprint": request.request_fingerprint,
        "kind": "suitability",
        "published_at": stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "status": "completed",
        "payload": result.model_dump(mode="json"),
        "error_code": None,
    }
    response = body | {"response_id": fingerprint(body)}
    OrchestrationResponse.model_validate(response)
    return response


def finish(settings, client, request_id, dispatch_id, nonce, draft):
    grant = verify_grant(settings, client, request_id, dispatch_id, nonce)
    if not grant or grant["status"] != "lease_verified":
        raise QueueError("Verified processing lease required")
    with open_queue(settings) as queue:
        request, dispatch, status = latest(queue, request_id)
        if dispatch != grant["dispatch"] or status != "published":
            raise QueueError("Assessment grant changed")
        context = assessment_context(queue, settings, request, dispatch, datetime.now(UTC))
        response = seal(request, context, draft, datetime.now(UTC))
    return publish(settings, client, request_id, dispatch_id, nonce, response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--context", action="store_true")
    mode.add_argument("--publish-draft", type=Path)
    parser.add_argument("--request")
    parser.add_argument("--dispatch")
    parser.add_argument("--nonce")
    args = parser.parse_args()
    if args.publish_draft and not all(
        value and re.fullmatch(r"[a-f0-9]{64}", value)
        for value in (args.request, args.dispatch, args.nonce)
    ):
        parser.error("Exact request, dispatch and nonce required")
    settings = Settings()
    with connect_bridge(settings) as client:
        result = (
            preflight(settings, client)
            if args.context
            else finish(
                settings,
                client,
                args.request,
                args.dispatch,
                args.nonce,
                read_json(args.publish_draft),
            )
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
