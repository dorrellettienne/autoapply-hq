"""Shared hourly budget for verified employer-feed recovery.

Unmapped employers remain in the hosted public research backlog.
No inference of vacancy closure or submission history is made.
"""

import argparse
import json
from datetime import UTC, datetime, timedelta

import requests
from pydantic import ValidationError

from ..config import Settings
from ..storage.application_repository import QueueError
from . import ashby_recovery, greenhouse_recovery, lever_recovery, workday_recovery
from .application_browser import Destination
from .ashby_recovery import norm
from .destination_recovery import recover, recovery_identity, recovery_plan, selected_applications
from .employer_board_registry import anchored_lookup, registry
from .orchestration import read_json, runner_lock, safe_write
from .worker_claim import open_queue


def adapter_for(employer, anchors=None, conflicts=()):
    key = norm(employer)
    if key in conflicts:
        return None
    anchor = (anchors or {}).get(key)
    static = None
    slug = None
    if key in ashby_recovery.BOARDS:
        static, slug = "ashby", ashby_recovery.BOARDS[key].slug
    elif key in lever_recovery.BOARDS:
        static, slug = "lever", lever_recovery.BOARDS[key].slug
    elif key in greenhouse_recovery.BOARDS:
        static, slug = "greenhouse", greenhouse_recovery.BOARDS[key].slug
    elif key in workday_recovery.BOARDS:
        static, slug = "workday", workday_recovery.BOARDS[key][2]
    if anchor and static and (anchor.provider, anchor.slug) != (static, slug):
        return None
    return static or (anchor.provider if anchor else None)


def coverage(settings):
    with open_queue(settings) as queue:
        offers = recovery_plan(queue, settings.orchestration_directory, 100000)["offers"]
        anchors, conflicts = registry(queue)
        selected = selected_applications(queue)
        mapped = [
            {
                "application_id": offer["application_id"],
                "provider": provider,
                "freshness_rank": offer["freshness_rank"],
                "manual_priority": offer.get("manual_priority", 0),
                "selected": offer["application_id"] in selected,
            }
            for offer in offers
            if (provider := adapter_for(offer["employer"], anchors, conflicts))
        ]
    return {
        "backlog": len(offers),
        "mapped": mapped,
        "unmapped": len(offers) - len(mapped),
        "learned_boards": len(anchors),
        "conflicting_employers": len(conflicts),
    }


def lookup(settings, app_id, provider):
    with open_queue(settings) as queue:
        offer = next(
            (
                o
                for o in recovery_plan(queue, settings.orchestration_directory, 100000)["offers"]
                if o["application_id"] == app_id
            ),
            None,
        )
        anchors, conflicts = registry(queue)
        if not offer or adapter_for(offer["employer"], anchors, conflicts) != provider:
            return {"status": "no_longer_eligible"}, None
        job = queue.view(queue.repo.get(app_id))["vacancy"]
        identity = recovery_identity(job)
        if not identity:
            return {"status": "incomplete_identity"}, None
        anchor = anchors.get(norm(job.employer))
        if anchor and adapter_for(job.employer) is None:
            result = anchored_lookup(job, anchor)
        elif provider == "workday":
            result = workday_recovery.lookup(job)
        elif provider == "greenhouse":
            result = greenhouse_recovery.lookup(queue, job)
        else:
            adapter = ashby_recovery if provider == "ashby" else lever_recovery
            result = adapter.lookup(job)
    return result, identity


def stage_public_feed(settings, app_id, candidate, *, expected_identity):
    return recover(
        settings, app_id, candidate, expected_identity=expected_identity, strategy="feed"
    )


def batch(
    settings, *, limit=2, timestamp=None, plan=coverage, find=lookup, stage=stage_public_feed
):
    if not 1 <= limit <= 2:
        raise ValueError("Employer recovery budget must be one or two attempts")
    stamp = timestamp or datetime.now(UTC)
    folder = settings.orchestration_directory / "employer-feed-recovery"
    receipt = folder / "latest.json"
    with runner_lock(folder):
        if receipt.exists():
            previous = read_json(receipt)
            if previous.get("cadence_version") == 2 and stamp < datetime.fromisoformat(
                previous["next_due"]
            ):
                return {
                    "status": "not_due",
                    "next_due": previous["next_due"],
                    "previous_status": previous["status"],
                }
        current = plan(settings)
        result = {
            "status": "running",
            "started_at": stamp.isoformat(),
            "next_due": (stamp + timedelta(minutes=5)).isoformat(),
            "cadence_version": 2,
            "backlog": current["backlog"],
            "mapped": len(current["mapped"]),
            "unmapped": current["unmapped"],
            "attempted": 0,
            "staged": 0,
            "outcomes": [],
        }
        # A restart cannot spend the same hourly reservation again.
        safe_write(receipt, result)

        # Rotate attempts independently of the hosted research ledger.
        def last(item):
            path = folder / "attempts" / f"{item['application_id']}.json"
            return read_json(path).get("attempted_at", "") if path.exists() else ""

        def eligible(item):
            path = folder / "attempts" / f"{item['application_id']}.json"
            if not path.exists():
                return True
            previous = read_json(path)
            if previous.get("status") not in {
                "no_exact_public_match",
                "employer_verification_inconclusive",
            }:
                return True
            cooldown = timedelta(hours=1) if item.get("selected") else timedelta(days=1)
            return stamp - datetime.fromisoformat(previous["attempted_at"]) >= cooldown

        offers = sorted(
            (item for item in current["mapped"] if eligible(item)),
            key=lambda item: (
                not item.get("selected", False),
                last(item),
                item.get("freshness_rank", 2),
                -item.get("manual_priority", 0),
            ),
        )
        result["cooldown_skipped"] = len(current["mapped"]) - len(offers)
        # Public feed lookups are deterministic and use the existing bounded
        # local cycle. The shared hourly reservation is for fallback research.
        allocation = {"offers": offers[:limit]}
        result["budget"] = "local_public_feed"
        safe_write(receipt, result)
        for item in allocation["offers"]:
            app_id, provider = item["application_id"], item["provider"]
            result["attempted"] += 1
            safe_write(receipt, result)
            safe_write(
                folder / "attempts" / f"{app_id}.json",
                {"attempted_at": stamp.isoformat(), "provider": provider},
            )
            try:
                found, identity = find(settings, app_id, provider)
                status = found["status"]
                if status == "exact_public_candidate" and identity:
                    candidate = Destination.model_validate(found["destination"])
                    status = stage(settings, app_id, candidate, expected_identity=identity)[
                        "status"
                    ]
                if status in {"verified_handoff_staged", "public_listing_verified_form_pending"}:
                    result["staged"] += 1
                if status == "provider_unavailable":
                    result["status"] = "provider_blocked"
            except (
                requests.RequestException,
                QueueError,
                ValidationError,
                OSError,
                ValueError,
            ) as exc:
                status = "provider_or_verification_blocked"
                result["status"] = "provider_blocked"
                if "HTTP 429" in str(exc):
                    result["next_due"] = (stamp + timedelta(hours=24)).isoformat()
            result["outcomes"].append(item | {"status": status})
            safe_write(
                folder / "attempts" / f"{app_id}.json",
                {"attempted_at": stamp.isoformat(), "provider": provider, "status": status},
            )
            safe_write(receipt, result)
            if result["status"] == "provider_blocked":
                break
        if result["status"] == "running":
            result["status"] = "completed"
        result["finished_at"] = datetime.now(UTC).isoformat()
        safe_write(receipt, result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Spend one bounded recovery batch")
    args = parser.parse_args()
    settings = Settings()
    print(json.dumps(batch(settings) if args.run else coverage(settings)))


if __name__ == "__main__":
    main()
