"""Guarded migration of hosted public recovery to the hourly preparation worker.

An existing standalone owner stays authoritative until explicitly paused.
Shadow mode never reserves budget or starts external research. Exact occurrence
receipts prevent repeated reservations by the same combined hourly invocation.
"""

import argparse
import json
from datetime import UTC, datetime, timedelta

from ..config import Settings
from ..storage.application_repository import QueueError
from .destination_recovery import recovery_plan
from .employer_recovery_budget import reserve
from .orchestration import read_json, runner_lock, safe_write
from .worker_claim import open_queue

SAFE_AI = {
    "no_cv_offer",
    "no_eligible_offer",
    "durable_assessment_staged",
    "durable_cv_review_staged",
    "cv_review_already_staged",
    "registered",
    "screening_response_published",
    "verified_capability_unavailable",
}
CRITICAL_AI = {
    "context_ready",
    "awaiting_context",
    "plan_staged",
    "durable_cv_plan_staged",
    "claim_written",
    "awaiting_cv_grant",
    "capture_ready",
    "published",
    "review_required",
}


def route(scheduled_for, standalone_state, ai_state, stamp):
    """Use a verified intended hourly occurrence, not actual pickup hour."""
    try:
        occurrence = datetime.fromisoformat(scheduled_for.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise QueueError("Invalid hourly occurrence") from exc
    if occurrence.utcoffset() is None or stamp.utcoffset() is None:
        raise QueueError("Hourly occurrence needs an offset")
    occurrence = occurrence.astimezone(UTC)
    if occurrence.minute or occurrence.second or occurrence.microsecond:
        raise QueueError("Expected the existing top-of-hour preparation occurrence")
    if not occurrence - timedelta(minutes=15) <= stamp < occurrence + timedelta(minutes=45):
        raise QueueError("Hourly occurrence is outside the bounded pickup window")
    key = occurrence.strftime("%Y%m%dT%H0000Z")
    result = {
        "slot": key,
        "scheduled_for": occurrence.isoformat(),
        "standalone_state": standalone_state,
        "ai_state": ai_state,
    }
    if standalone_state not in {"enabled", "paused"}:
        return result | {"status": "ownership_unverified"}
    if standalone_state == "enabled":
        return result | {"status": "shadow_only"}
    if ai_state not in SAFE_AI:
        return result | {
            "status": "deferred_for_ai_continuity"
            if ai_state in CRITICAL_AI
            else "ai_outcome_unverified"
        }
    return result | {"status": "eligible_combined_recovery"}


def run(
    settings,
    scheduled_for,
    standalone_state,
    ai_state,
    *,
    execute=False,
    stamp=None,
    planner=None,
    allocator=reserve,
):
    stamp = stamp or datetime.now(UTC)
    result = route(scheduled_for, standalone_state, ai_state, stamp)
    if result["status"] in {"ownership_unverified", "ai_outcome_unverified"}:
        return result | {"reserved": 0, "offers": []}
    folder = settings.orchestration_directory / "recovery-migration"
    path = folder / f"{result['slot']}.json"
    with runner_lock(folder):
        if path.exists():
            prior = read_json(path)
            # A shadow receipt can never be replayed as an execution grant.
            if prior.get("execution_requested"):
                return result | {
                    "status": "occurrence_already_consumed",
                    "reserved": 0,
                    "offers": [],
                }
        if result["status"] != "eligible_combined_recovery" or not execute:
            receipt = result | {
                "execution_requested": False,
                "reserved": 0,
                "offers": [],
                "observed_at": stamp.isoformat(),
            }
            if result["status"] == "eligible_combined_recovery":
                receipt["status"] = "ready_but_not_executed"
            safe_write(path, receipt)
            return receipt
        if planner is None:
            with open_queue(settings) as queue:
                plan = recovery_plan(queue, settings.orchestration_directory, 100000)
        else:
            plan = planner(settings)
        # Persist the occurrence before the budget reservation. An ambiguous
        # interruption is not permission to reserve again in the same slot.
        receipt = result | {
            "execution_requested": True,
            "reserved": 0,
            "offers": [],
            "observed_at": stamp.isoformat(),
            "status": "reservation_started",
        }
        safe_write(path, receipt)
        allocation = allocator(
            settings.orchestration_directory, "hosted", plan["offers"], stamp=stamp
        )
        receipt.update(allocation, counts=plan["counts"])
        safe_write(path, receipt)
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduled-for", required=True)
    parser.add_argument(
        "--standalone-state", required=True, choices=["enabled", "paused", "unknown"]
    )
    parser.add_argument("--ai-state", required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    # This CLI is only a local guard; the hosted caller must independently
    # verify the actual task ownership state before passing it. It does not
    # query or disable the standalone automation.
    print(
        json.dumps(
            run(
                Settings(),
                args.scheduled_for,
                args.standalone_state,
                args.ai_state,
                execute=args.execute,
            )
        )
    )


if __name__ == "__main__":
    main()
