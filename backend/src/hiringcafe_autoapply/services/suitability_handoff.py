"""Durable suitability-only handoff. The existing sole runner owns completion."""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from ..config import Settings
from ..integrations.google_bridge import connect_bridge
from ..integrations.hiringcafe import ProviderError
from ..models.orchestration import OrchestrationResponse
from ..storage.application_repository import QueueError
from .bridge import RESPONSE_TAB, read_hosted_response, receive
from .orchestration import read_json, request_status, runner_lock, safe_write
from .worker_claim import check_offer, latest, open_queue, verify_grant
from .worker_publish import publish
from .worker_suitability import assessment_context, seal

TERMINAL = {"registered", "review_required"}
ID = re.compile(r"[a-f0-9]{64}")


def folder(settings):
    return settings.orchestration_directory / "suitability-handoff"


def validate_handoff(value, stem):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "request_id", "dispatch_id", "draft"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not isinstance(value["request_id"], str)
        or not ID.fullmatch(value["request_id"])
        or value["dispatch_id"] != stem
        or not ID.fullmatch(stem)
        or not isinstance(value["draft"], dict)
    ):
        raise QueueError("Invalid suitability handoff")
    return value


def staged_paths(settings):
    return sorted(
        p
        for p in (folder(settings) / "inbox").glob("*.json")
        if p.is_file() and not p.is_symlink() and ID.fullmatch(p.stem)
    )


def receipt_path(settings, dispatch_id):
    return folder(settings) / "receipts" / f"{dispatch_id}.json"


def receipt(settings, dispatch_id):
    path = receipt_path(settings, dispatch_id)
    return read_json(path) if path.exists() else {}


def stage(settings, client, request_id, dispatch_id, draft):
    if not ID.fullmatch(request_id) or not ID.fullmatch(dispatch_id):
        raise QueueError("Exact request and dispatch required")
    value = validate_handoff(
        {"version": 1, "request_id": request_id, "dispatch_id": dispatch_id, "draft": draft},
        dispatch_id,
    )
    with runner_lock(folder(settings)):
        target = folder(settings) / "inbox" / f"{dispatch_id}.json"
        if target.exists():
            if read_json(target) != value:
                raise QueueError("Existing durable handoff differs")
            return {"status": "handoff_already_staged", "dispatch_id": dispatch_id}
        if any(
            receipt(settings, p.stem).get("status") not in TERMINAL for p in staged_paths(settings)
        ):
            raise QueueError("An existing durable assessment still awaits reconciliation")
        offer = check_offer(settings, client, request_id, dispatch_id, suitability_only=True)
        if offer["kind"] != "suitability":
            raise QueueError("Only suitability can use this handoff")
        with open_queue(settings) as queue:
            request, dispatch, status = latest(queue, request_id)
            if (
                status != "published"
                or dispatch["id"] != dispatch_id
                or dispatch.get("claim_nonce")
            ):
                raise QueueError("Offer changed before durable staging")
            context = assessment_context(queue, settings, request, dispatch, datetime.now(UTC))
            seal(request, context, draft, datetime.now(UTC))  # Validate, do not publish.
        safe_write(target, value)
        return {
            "status": "durable_assessment_staged",
            "request_id": request_id,
            "dispatch_id": dispatch_id,
        }


def current(settings):
    for path in staged_paths(settings):
        if receipt(settings, path.stem).get("status") not in TERMINAL:
            return path
    return None


def record(settings, value, status, **fields):
    result = {
        "request_id": value["request_id"],
        "dispatch_id": value["dispatch_id"],
        "status": status,
        **fields,
    }
    safe_write(receipt_path(settings, value["dispatch_id"]), result)
    return result


def begin(settings, client):
    """Claim exact staged offer, never grant a lease or claim unrelated work."""
    with runner_lock(folder(settings)):
        path = current(settings)
        if path is None:
            return {"status": "no_handoff"}
        value = validate_handoff(read_json(path), path.stem)
        rid, did = value["request_id"], value["dispatch_id"]
        with open_queue(settings) as queue:
            state = request_status(queue.repo, rid)
            if state == "completed":
                return {"status": "awaiting_receipt_reconciliation"}
            if state != "pending":
                return record(settings, value, "review_required", reason="request_not_pending")
            request, dispatch, status = latest(queue, rid)
            if dispatch["id"] != did or datetime.now(UTC) >= datetime.fromisoformat(
                dispatch["expires_at"]
            ):
                return record(settings, value, "review_required", reason="offer_expired_or_changed")
            try:
                context = assessment_context(queue, settings, request, dispatch, datetime.now(UTC))
                seal(request, context, value["draft"], datetime.now(UTC))
            except (QueueError, ValidationError, ValueError):
                return record(
                    settings, value, "review_required", reason="assessment_context_changed"
                )
            if dispatch.get("claim_nonce"):
                return {"status": "claim_already_registered"}
            if status != "published":
                return record(settings, value, "review_required", reason="offer_not_published")
        try:
            with runner_lock(settings.orchestration_directory / "worker-claim"):
                check_offer(settings, client, rid, did, claim=True, suitability_only=True)
        except QueueError:
            # The exact claim may already have been written before an interruption.
            # Only sync_bridge may verify and grant it. Do not overwrite the slot.
            return {"status": "claim_needs_dispatcher_check"}
        return record(settings, value, "claim_written")


def complete(queue, settings, client):
    """After normal bridge sync, verify grant, freeze response, publish and import."""
    with runner_lock(folder(settings)):
        path = current(settings)
        if path is None:
            return {"status": "no_handoff"}
        value = validate_handoff(read_json(path), path.stem)
        rid, did = value["request_id"], value["dispatch_id"]
        frozen = folder(settings) / "sealed" / f"{did}.json"
        state = request_status(queue.repo, rid)
        if state == "completed":
            if not frozen.exists():
                return record(settings, value, "review_required", reason="unbound_completion")
            response = OrchestrationResponse.model_validate(read_json(frozen))
            if not queue.repo.db.execute(
                "SELECT 1 FROM orchestration_responses WHERE request_id=? "
                "AND response_id=? AND status='completed'",
                (rid, response.response_id),
            ).fetchone():
                return record(settings, value, "review_required", reason="different_completion")
            return record(settings, value, "registered", response_id=response.response_id)
        if state != "pending":
            return record(settings, value, "review_required", reason="request_not_pending")
        with open_queue(settings) as check:
            request, dispatch, status = latest(check, rid)
            if dispatch["id"] != did:
                return record(settings, value, "review_required", reason="fence_changed")
            nonce = dispatch.get("claim_nonce")
            if datetime.now(UTC) >= datetime.fromisoformat(dispatch["lease_expires_at"]):
                return record(settings, value, "review_required", reason="lease_expired")
            if status != "published" or not nonce:
                return {"status": "awaiting_grant"}
            try:
                context = assessment_context(check, settings, request, dispatch, datetime.now(UTC))
                seal(request, context, value["draft"], datetime.now(UTC))
            except (QueueError, ValidationError, ValueError):
                return record(
                    settings, value, "review_required", reason="assessment_context_changed"
                )
        grant = verify_grant(settings, client, rid, did, nonce)
        if not grant or grant["status"] != "lease_verified":
            return {"status": "awaiting_grant"}
        if frozen.exists():
            raw = read_json(frozen)
            response = OrchestrationResponse.model_validate(raw)
            expected = seal(request, context, value["draft"], response.published_at)
            if raw != expected:
                return record(settings, value, "review_required", reason="frozen_response_conflict")
        else:
            raw = seal(request, context, value["draft"], datetime.now(UTC))
            safe_write(frozen, raw)
        result = publish(settings, client, rid, did, nonce, raw)
        if result["status"] not in {
            "private_response_published_and_read_back",
            "response_replayed",
        }:
            raise QueueError("Publication not verified")
        row = result["row"]
        values = client.values(RESPONSE_TAB, f"A{row}:M{row}")
        if len(values) != 1:
            raise QueueError("Published row missing")
        wrapper = read_hosted_response(queue, client, values[0])
        if wrapper != {"dispatch": dispatch, "response": raw}:
            raise QueueError("Published row differs from frozen response")
        receive(queue, settings, client, wrapper)
        if (
            request_status(queue.repo, rid) != "completed"
            or not queue.repo.db.execute(
                "SELECT 1 FROM orchestration_responses WHERE request_id=? "
                "AND response_id=? AND status='completed'",
                (rid, raw["response_id"]),
            ).fetchone()
        ):
            raise QueueError("Exact response registration not verified")
        return record(settings, value, "registered", response_id=raw["response_id"], row=row)


def bounded(action, *args):
    try:
        return action(*args)
    except (
        QueueError,
        ProviderError,
        ValidationError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        # Do not print private payloads, tokens or claim nonce.
        return {"status": "blocked", "reason": type(exc).__name__}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--request", required=True)
    parser.add_argument("--dispatch", required=True)
    args = parser.parse_args()
    settings = Settings()
    with connect_bridge(settings) as client:
        print(
            json.dumps(stage(settings, client, args.request, args.dispatch, read_json(args.stage)))
        )


if __name__ == "__main__":
    main()
