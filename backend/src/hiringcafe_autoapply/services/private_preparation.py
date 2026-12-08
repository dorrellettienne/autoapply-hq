"""Stage eligible private CV requests, bounded by the existing standing policy."""

import json
import re
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from ..models.application import State
from ..models.orchestration import OrchestrationRequest
from ..storage.application_repository import QueueError
from .application_browser import latest_observation
from .application_queue import STOP, SUBMISSION
from .bridge import active_policy_row, effective_policy, interest_ids, policy_for
from .freshness import automatic_age_allowed, job_bucket
from .freshness import rank as freshness_rank
from .orchestration import issue_request

VIDEO = re.compile(
    r"\b(pre[- ]?record(?:ed|ing)? video|record (?:a|your|an introductory) video|"
    r"recorded video|video (?:application|submission|assessment)|loom video)\b",
    re.I,
)


def eligibility_reason(view, policy_ids, existing, observation):
    app, job = view["application"], view["vacancy"]
    if not job or app.id not in policy_ids:
        return "outside_policy"
    if app.state in STOP | SUBMISSION | {State.APPROVED, State.FAILED}:
        return "inactive"
    if app.materials_version or app.id in existing:
        return "materials_or_preparation_exists"
    if job.availability == "closed":
        return "vacancy_closed"
    blocking_issues = [issue for issue in view["issues"] if issue != "vacancy_unknown"]
    if blocking_issues or app.history_status != "clear":
        return "eligibility_unverified"
    return preparation_blocker(view, observation)


def preparation_blocker(view, observation=None):
    """Use the selected opportunity to prepare; defer employer form checks until review."""
    job = view["vacancy"]
    if not (job.employer or "").strip() or not (job.title or "").strip():
        return "vacancy_identity_missing"
    if not (job.description or "").strip():
        return "description_missing"
    if job.availability == "closed":
        return "vacancy_closed"
    if VIDEO.search(job.description) or any(
        VIDEO.search(field.get("label", "")) for field in (observation or {}).get("fields", [])
    ):
        return "recorded_video_requires_review"
    return None


def stage_batch(queue, settings, directory, *, limit=5, timestamp=None, application_ids=None):
    """No approval, history edits, submission or new permission. Queue at most five/day."""
    timestamp = timestamp or datetime.now(UTC)
    row = active_policy_row(queue.repo)
    if not row:
        return {"created": 0, "status": "awaiting_policy", "applications": []}
    policy = effective_policy(queue.repo, row)
    nominated = interest_ids(queue.repo, row)
    if (
        timestamp >= policy.expires_at
        or policy.master_document_id != settings.google_cv_document_id
        or policy.private_folder_id != settings.bridge_folder_id
    ):
        return {"created": 0, "status": "awaiting_policy", "applications": []}
    requests = [
        OrchestrationRequest.model_validate_json(raw)
        for (raw,) in queue.repo.db.execute("SELECT payload FROM orchestration_requests")
        if json.loads(raw)["kind"] == "preparation"
    ]
    # Existing, retired and expired preparation requests require explicit recovery;
    # do not silently create another one. Include manual nominations in daily cap.
    existing = {request.application_id for request in requests}
    timezone = ZoneInfo(settings.timezone)
    today = timestamp.astimezone(timezone).date()
    already = sum(request.created_at.astimezone(timezone).date() == today for request in requests)
    counts = Counter()
    staged = []
    views = queue.queue()
    # Hold the daily allowance for genuinely new, active opportunities whose checks
    # are still outstanding. Registered/pending CVs already have a route to completion.
    fresh_pending = any(
        job_bucket(v["vacancy"], timestamp) == "fresh"
        and v["application"].id in policy.application_ids
        and v["application"].state not in STOP | SUBMISSION | {State.APPROVED, State.FAILED}
        and v["application"].history_status not in {"previously_submitted", "submission_unverified"}
        and not v["application"].materials_version
        and v["application"].id not in existing
        and v["vacancy"].availability != "closed"
        for v in views
    )
    for view in sorted(
        views,
        key=lambda v: (
            v["application"].id not in nominated,
            freshness_rank(v["vacancy"], timestamp),
        ),
    ):
        if already + len(staged) >= limit:
            break
        app = view["application"]
        if application_ids is not None and app.id not in application_ids:
            continue
        if app.id not in nominated and not automatic_age_allowed(
            view["vacancy"], timestamp, fresh_pending=fresh_pending
        ):
            counts["freshness_deferred"] += 1
            continue
        reason = eligibility_reason(
            view, set(policy.application_ids), existing, latest_observation(queue.repo, app.id)
        )
        if reason:
            counts[reason] += 1
            continue
        try:
            prepared = queue.preparation_request(app.id, policy.evidence_ids, ["cv"], [])
            payload = {"preparation": prepared.model_dump(mode="json"), "expected_version": 0}
            policy_for(queue, settings, SimpleNamespace(application_id=app.id, payload=payload))
            added, request = issue_request(queue.repo, directory, app, "preparation", payload)
        except QueueError:
            counts["staging_requires_review"] += 1
            continue
        if added:
            staged.append({"application_id": app.id, "request_id": request.request_id})
            existing.add(app.id)
    return {
        "status": "staged" if staged else "no_new_eligible_preparation",
        "created": len(staged),
        "applications": staged,
        "daily_limit": limit,
        "already_created_today": already,
        "skipped": dict(counts),
    }
