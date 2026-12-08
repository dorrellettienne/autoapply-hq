"""Reconcile captured preparation checkpoints inside the existing sole runner."""

import json
from datetime import UTC, datetime

from ..storage.application_repository import QueueError
from . import cv_handoff, cv_recovery
from .orchestration import request_status, safe_write


def reconcile(queue, settings, client):
    if cv_recovery.active(settings) or cv_handoff.current(settings):
        return {"status": "existing_handoff_resuming"}
    rows = queue.repo.db.execute(
        "SELECT d.payload,r.payload FROM bridge_dispatches d "
        "JOIN orchestration_requests r ON r.request_id=d.request_id "
        "WHERE d.status IN ('published','review_required') "
        "AND json_extract(r.payload,'$.kind')='preparation' "
        "AND d.fence=(SELECT max(x.fence) FROM bridge_dispatches x "
        "WHERE x.request_id=d.request_id) ORDER BY d.sheet_row"
    ).fetchall()
    outcomes = []
    stamp = datetime.now(UTC)
    for raw, request_raw in rows:
        dispatch, request = json.loads(raw), json.loads(request_raw)
        did, rid = dispatch["id"], dispatch["request_id"]
        if (
            not dispatch.get("claim_nonce")
            or stamp < datetime.fromisoformat(dispatch["lease_expires_at"])
            or request_status(queue.repo, rid) != "pending"
        ):
            continue
        receipt = cv_handoff.read_optional(cv_handoff.path(settings, did, "receipts")) or {}
        # Never treat rejected/changed/ambiguous work as a reboot interruption.
        if receipt.get("status") != "review_required" or receipt.get("reason") != "lease_expired":
            continue
        try:
            verified = cv_recovery.verify_source(queue, settings, client, did, require_review=False)
            result = cv_recovery.stage(settings, did, verified, allow_missing_review=True)
        except (QueueError, OSError, ValueError, KeyError, TypeError) as exc:
            result = {"status": "review_required", "reason": str(exc)[:200]}
        outcomes.append({"application_id": request["application_id"], "dispatch_id": did, **result})
        if result["status"] in {"recovery_staged", "recovery_already_staged"}:
            break
    report = {"checked_at": stamp.isoformat(), "outcomes": outcomes}
    safe_write(settings.orchestration_directory / "restart-recovery.json", report)
    return report
