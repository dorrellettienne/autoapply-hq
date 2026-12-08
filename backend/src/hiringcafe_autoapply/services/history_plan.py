"""Read-only, ranked application-history review plan. No negative inference."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime

from ..config import Settings
from ..models.application import State, fingerprint
from .application_browser import latest_observation
from .application_history import BLOCKING, effective_history
from .application_queue import STOP, SUBMISSION
from .bridge import effective_policy
from .freshness import ORDER, bucket
from .hq import protected
from .private_preparation import preparation_blocker
from .worker_claim import open_queue


def history_plan(queue, settings, limit=10, timestamp=None):
    timestamp = timestamp or datetime.now(UTC)
    row = queue.repo.db.execute(
        "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    policy = effective_policy(queue.repo, row) if row else None
    authorised = (
        set(policy.application_ids)
        if policy
        and timestamp < policy.expires_at
        and policy.master_document_id == settings.google_cv_document_id
        and policy.private_folder_id == settings.bridge_folder_id
        else set()
    )
    existing = {
        data["application_id"]
        for (raw,) in queue.repo.db.execute("SELECT payload FROM orchestration_requests")
        if (data := json.loads(raw))["kind"] == "preparation"
    }
    counts = Counter()
    review = []
    blocked = []
    for view in queue.queue():
        app, job = view["application"], view["vacancy"]
        if not job or protected(job.employer):
            continue
        if app.state in STOP | SUBMISSION | {State.APPROVED} or job.availability == "closed":
            continue
        if app.history_status != "unknown":
            continue
        history = effective_history(queue.repo, app, job)
        counts[history["outcome"]] += 1
        item = {
            "application_id": app.id,
            "hiringcafe_id": app.hiringcafe_id,
            "employer": job.employer,
            "title": job.title,
            "url": str(
                job.canonical_application_url or job.application_url or job.hiringcafe_url or ""
            ),
            "posted_at": str(job.posted_at) if job.posted_at else None,
            "score": view["effective_score"],
            "history_outcome": history["outcome"],
            "history_fingerprint": history["fingerprint"],
            "other_blockers": [
                x for x in view["issues"]
                if x not in {"submission_history_unknown", "vacancy_unknown"}
            ],
            "employer_availability_verified": bool(view.get("employer_availability")),
            "policy_authorised": app.id in authorised,
            "description_present": bool((job.description or "").strip()),
        }
        # This is a forecast only, not a history or preparation state change.
        if app.id not in authorised:
            blocker = "outside_policy"
        elif app.state == State.FAILED:
            blocker = "inactive"
        elif app.materials_version or app.id in existing:
            blocker = "materials_or_preparation_exists"
        elif item["other_blockers"]:
            blocker = "other_eligibility_issues"
        else:
            blocker = preparation_blocker(view, latest_observation(queue.repo, app.id))
        item["remaining_preparation_blocker"] = blocker
        item["unlocks_preparation"] = blocker is None and history["outcome"] not in BLOCKING
        item["review_fingerprint"] = fingerprint(item)
        if history["outcome"] in BLOCKING:
            blocked.append(item | {"next_action": "review_existing_history_evidence"})
            continue
        # Rank confirmations that would unlock useful private work first.
        item["next_action"] = "candidate_confirmation_required"
        review.append(item)
    review.sort(
        key=lambda x: (
            -ORDER[bucket(x["posted_at"], timestamp)],
            x["unlocks_preparation"],
            x["employer_availability_verified"],
            x["policy_authorised"],
            x["description_present"],
            x["score"] if x["score"] is not None else -1,
        ),
        reverse=True,
    )
    return {
        "as_of": timestamp.isoformat(),
        "status": "read_only_review_plan",
        "counts": dict(counts),
        "candidate_confirmation_total": len(review),
        "possible_prior_application_total": len(blocked),
        "candidate_confirmation": review[:limit],
        "possible_prior_application": blocked[:limit],
        "limit_per_category": limit,
        "history_changed": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, choices=range(1, 101), metavar="1-100")
    args = parser.parse_args()
    settings = Settings()
    with open_queue(settings) as queue:
        print(json.dumps(history_plan(queue, settings, args.limit)))


if __name__ == "__main__":
    main()
