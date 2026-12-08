"""Durable CV checkpoints; only the existing runner may execute native writes.

AI stages actual initial ATS + tailored plan, then actual final ATS + review.
Local operations continue after the hosted session ends. A final review must
still arrive before the real lease expires. No automatic lease extension.
"""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from ..config import Settings
from ..integrations.hiringcafe import ProviderError
from ..models.application import fingerprint
from ..models.orchestration import OrchestrationResponse
from ..storage.application_repository import QueueError
from .hybrid_ats import build_stage
from .orchestration import read_json, request_status, runner_lock, safe_write
from .worker_capture import NativeRevisionChanged, capture
from .worker_claim import check_offer, latest, open_queue, signal_bridge, verify_grant
from .worker_cv_finish import build_review, seal_completed
from .worker_cv_preflight import context
from .worker_native_edit import apply, proposed
from .worker_publish import publish
from .worker_selection import select_offers

ID = re.compile(r"[a-f0-9]{64}")
TERMINAL = {"registered", "review_required"}
MAX_IN_FLIGHT = 3
PLAN_FIELDS = {
    "context_fingerprint",
    "plan",
    "initial_structure_result",
    "initial_assessed_at",
    "keyword_terms",
}


def folder(settings):
    return settings.orchestration_directory / "cv-handoff"


def path(settings, did, kind):
    if not isinstance(did, str) or not ID.fullmatch(did):
        raise QueueError("Exact dispatch ID required")
    return folder(settings) / kind / f"{did}.json"


def read_optional(p):
    if p.is_symlink():
        raise QueueError("Private checkpoint cannot be a symlink")
    return read_json(p) if p.is_file() else None


def record(settings, rid, did, status, **fields):
    result = {
        "request_id": rid,
        "dispatch_id": did,
        "status": status,
        "updated_at": datetime.now(UTC).isoformat(),
        **fields,
    }
    safe_write(path(settings, did, "receipts"), result)
    return result


def active_dispatches(settings):
    """Exact durable nonterminal plans, reconstructed after every restart."""
    result = []
    for p in sorted((folder(settings) / "plans").glob("*.json")):
        if not p.is_file() or p.is_symlink() or not ID.fullmatch(p.stem):
            continue
        receipt = read_optional(path(settings, p.stem, "receipts")) or {}
        if receipt.get("status") not in TERMINAL:
            result.append(p.stem)
    return result


def current(settings):
    """Legacy existence/first-dispatch view; never use for targeted ownership."""
    return next(iter(active_dispatches(settings)), None)


def highest(settings):
    active = set(active_dispatches(settings))
    apps = {
        load_context(settings, did)["context"]["offer"].get("application_id")
        for did in active
    } - {None}
    with open_queue(settings) as queue:
        offers = select_offers(queue, settings, "hosted-chatgpt", datetime.now(UTC))["offers"]
        return next(
            (
                offer for offer in offers
                if offer["dispatch_id"] not in active
                and offer.get("application_id") not in apps
            ),
            None,
        )


def context_digest(c):
    # Exclude only descriptive status labels; bind the exact revision, evidence,
    # current offer, full original CV, native reservation and vacancy.
    return fingerprint(c)


def refresh(settings, client):
    """Runner-owned read-only preflight cache, serialized with staging."""
    with runner_lock(folder(settings)):
        return _refresh(settings, client)


def _refresh(settings, client):
    from . import cv_recovery

    if cv_recovery.active(settings) or len(active_dispatches(settings)) >= MAX_IN_FLIGHT:
        return {"status": "cv_capacity_or_recovery_pending"}
    offer = highest(settings)
    if not offer or offer["kind"] != "preparation":
        return {"status": "no_new_cv_context"}
    did = offer["dispatch_id"]
    if read_optional(path(settings, did, "plans")):
        return {"status": "cv_handoff_needs_review", "dispatch_id": did}
    cached = read_optional(path(settings, did, "contexts"))
    if cached:
        age = datetime.now(UTC) - datetime.fromisoformat(cached["checked_at"])
        if timedelta(0) <= age < timedelta(minutes=10) and read_optional(
            path(settings, did, "ai-contexts")
        ):
            return {"status": "cv_context_cached", "dispatch_id": did}
    c = context(settings, client, offer["request_id"], did, durable_cv=True)
    if c["offer"]["dispatch_id"] != did or c["offer"]["request_id"] != offer["request_id"]:
        raise QueueError("Preflight selection changed")
    return cache_context(settings, did, c)


def cache_context(settings, did, c):
    """Persist a new AI input; staging requires ATS evidence after checked_at."""
    value = {
        "context": c,
        "context_fingerprint": context_digest(c),
        "checked_at": datetime.now(UTC).isoformat(),
    }
    safe_write(path(settings, did, "contexts"), value)
    safe_write(
        path(settings, did, "ai-contexts"),
        {
            "context_fingerprint": value["context_fingerprint"],
            "checked_at": value["checked_at"],
            "offer": c["offer"],
            "copy_revision": c["copy_revision"],
            "original_text": c["original_text"],
            "ats_version": c.get("ats_version", 2),
            "evidence_coverage": c.get("evidence_coverage", []),
            "copy_rows": [{"index": i, "text": r["text"]} for i, r in enumerate(c["copy_rows"])],
            "vacancy": c["preparation"]["vacancy"],
            "evidence": c["preparation"]["evidence"],
        },
    )
    return {"status": "cv_context_cached", "dispatch_id": did}


def load_context(settings, did):
    value = read_optional(path(settings, did, "contexts"))
    if not value or context_digest(value["context"]) != value["context_fingerprint"]:
        raise QueueError("Verified durable CV context unavailable")
    return value


def validate_plan(cached, draft):
    if not isinstance(draft, dict) or set(draft) != PLAN_FIELDS:
        raise QueueError("Exact initial CV handoff fields required")
    if draft["context_fingerprint"] != cached["context_fingerprint"]:
        raise QueueError("AI plan refers to different verified context")
    c = cached["context"]
    if draft["plan"].get("copy_revision") != c["copy_revision"]:
        raise QueueError("AI plan revision differs")
    p = c["preparation"]
    proposed(c["copy_rows"], draft["plan"], {x["id"] for x in p["evidence"]})
    stamp = datetime.fromisoformat(draft["initial_assessed_at"])
    if stamp.utcoffset() is None or not (
        datetime.fromisoformat(cached["checked_at"]) <= stamp <= datetime.now(UTC)
    ):
        raise QueueError("Initial ATS timestamp is outside verified context")
    build_stage(
        p["vacancy"]["description"],
        c["original_text"],
        draft["keyword_terms"],
        draft["initial_structure_result"],
        p["vacancy"].get("title"),
    )


def stage_plan(settings, did, draft):
    from . import cv_recovery

    with runner_lock(folder(settings)):
        if cv_recovery.active(settings):
            raise QueueError("A reviewed CV recovery is already active")
        target = path(settings, did, "plans")
        prior = read_optional(target)
        if prior:
            if prior != draft:
                raise QueueError("Existing durable CV plan differs")
            return {"status": "cv_plan_already_staged", "dispatch_id": did}
        active = active_dispatches(settings)
        if len(active) >= MAX_IN_FLIGHT:
            raise QueueError("Durable CV capacity reached")
        cached = load_context(settings, did)
        app_id = cached["context"]["offer"].get("application_id")
        if app_id is not None and any(
            load_context(settings, other)["context"]["offer"].get("application_id") == app_id
            for other in active
        ):
            raise QueueError("This application already has an active CV")
        offer = highest(settings)
        if not offer or offer["dispatch_id"] != did or offer["kind"] != "preparation":
            raise QueueError("CV offer no longer highest eligible")
        if datetime.now(UTC) - datetime.fromisoformat(cached["checked_at"]) > timedelta(minutes=20):
            raise QueueError("CV context too old; await runner refresh")
        validate_plan(cached, draft)
        safe_write(target, draft)
        signal_bridge(settings, offer["request_id"], did, "claim")
        return {"status": "durable_cv_plan_staged", "dispatch_id": did}


def review_path(settings, did, receipt):
    kind = "revision-reviews" if receipt.get("revision_recheck") else "reviews"
    return path(settings, did, kind)


def capture_root(settings, did, receipt):
    root = settings.orchestration_directory / "worker-captures" / did
    return root / "revision-recheck" if receipt.get("revision_recheck") else root


def stage_review(settings, did, draft):
    with runner_lock(folder(settings)):
        receipt = read_optional(path(settings, did, "receipts")) or {}
        target = review_path(settings, did, receipt)
        prior = read_optional(target)
        if prior:
            if prior != draft:
                raise QueueError("Existing durable CV review differs")
            return {"status": "cv_review_already_staged", "dispatch_id": did}
        if receipt.get("status") != "capture_ready":
            raise QueueError("Exact captured CV is not ready for final review")
        stamp = datetime.fromisoformat(draft["final_assessed_at"])
        if stamp.utcoffset() is None or not (
            datetime.fromisoformat(receipt["updated_at"]) <= stamp <= datetime.now(UTC)
        ):
            raise QueueError("Final ATS timestamp is outside verified captured context")
        rid = receipt["request_id"]
        with open_queue(settings) as q:
            _, disp, status = latest(q, rid)
            if (
                disp["id"] != did
                or status != "published"
                or not disp.get("claim_nonce")
                or datetime.now(UTC) >= datetime.fromisoformat(disp["lease_expires_at"])
            ):
                raise QueueError("Active matching CV lease required")
        initial = read_json(path(settings, did, "plans"))
        for field in ("initial_structure_result", "initial_assessed_at", "keyword_terms"):
            if draft.get(field) != initial[field]:
                raise QueueError("Final review changed initial ATS evidence")
        cached = load_context(settings, did)["context"]
        from ..models.application import PreparationRequest

        root = capture_root(settings, did, receipt)
        captured = read_json(root / "receipt.json")
        cv = (root / "bytes" / "cv.txt").read_bytes().decode("utf-8-sig").strip()
        cv = cv.replace("\r\n", "\n")
        build_review(
            PreparationRequest.model_validate(cached["preparation"]),
            cached["native_plan"],
            {"revision": captured["document_revision"]},
            captured["files"],
            cached["original_text"],
            cv,
            draft,
            ats_version=cached.get("ats_version", 2),
        )
        safe_write(target, draft)
        signal_bridge(settings, rid, did, "response")
        return {"status": "durable_cv_review_staged", "dispatch_id": did}


def begin(settings, client, did=None):
    """Runner claims only after exact initial AI plan and fresh live revalidation."""
    with runner_lock(folder(settings)):
        did = did if did is not None else current(settings)
        if not did or did not in active_dispatches(settings):
            return {"status": "no_cv_handoff"}
        cached = load_context(settings, did)
        c = cached["context"]
        rid = c["offer"]["request_id"]
        draft = read_json(path(settings, did, "plans"))
        with open_queue(settings) as q:
            state = request_status(q.repo, rid)
            if state == "completed":
                return {"status": "awaiting_cv_registration_receipt"}
            if state != "pending":
                return record(settings, rid, did, "review_required", reason="request_not_pending")
            _, disp, status = latest(q, rid)
            if disp["id"] != did or datetime.now(UTC) >= datetime.fromisoformat(disp["expires_at"]):
                return record(settings, rid, did, "review_required", reason="offer_changed")
            if disp.get("claim_nonce"):
                return {"status": "cv_claim_registered"}
            if status != "published":
                return record(settings, rid, did, "review_required", reason="offer_not_published")
        validate_plan(cached, draft)
        fresh = context(settings, client, rid, did, durable_cv=True)
        if context_digest(fresh) != cached["context_fingerprint"]:
            return record(settings, rid, did, "review_required", reason="cv_context_changed")
        with runner_lock(settings.orchestration_directory / "worker-claim"):
            check_offer(settings, client, rid, did, claim=True, durable_cv=True)
        return record(settings, rid, did, "claim_written")


def retry_preclaim(settings, client, did):
    """Only retry a context mismatch before any claim, edit, capture or review.

    Revalidate the exact original context and preserve the terminal receipt.
    Caller must hold the sole runner lock; no new lease or remote write here.
    """
    from . import cv_recovery

    with runner_lock(folder(settings)):
        if current(settings) or cv_recovery.active(settings):
            raise QueueError("Another CV handoff is active")
        receipt = read_optional(path(settings, did, "receipts")) or {}
        if (
            receipt.get("status") != "review_required"
            or receipt.get("reason") != "cv_context_changed"
        ):
            raise QueueError("Only an unclaimed context mismatch can be retried")
        cached = load_context(settings, did)
        rid = cached["context"]["offer"]["request_id"]
        if receipt.get("request_id") != rid or receipt.get("dispatch_id") != did:
            raise QueueError("Preclaim receipt identity differs")
        if (
            any(path(settings, did, kind).exists() for kind in ("edits", "reviews"))
            or (settings.orchestration_directory / "worker-captures" / did).exists()
        ):
            raise QueueError("Existing CV side effects require reconciliation")
        draft = read_json(path(settings, did, "plans"))
        validate_plan(cached, draft)
        with open_queue(settings) as q:
            _, disp, status = latest(q, rid)
            if (
                disp["id"] != did
                or status != "published"
                or disp.get("claim_nonce")
                or datetime.now(UTC) >= datetime.fromisoformat(disp["expires_at"])
            ):
                raise QueueError("Exact original unclaimed offer required")
        fresh = context(settings, client, rid, did, durable_cv=True)
        if context_digest(fresh) != cached["context_fingerprint"]:
            raise QueueError("Original staged context genuinely changed")
        archive = path(settings, did, "preclaim-retries")
        if archive.exists():
            raise QueueError("Preclaim retry already used")
        safe_write(archive, receipt)
        result = record(settings, rid, did, "plan_staged", retry="exact_context_verified")
        signal_bridge(settings, rid, did, "claim")
        return result


def replan_preclaim(settings, client, did):
    """Runner-only, bounded restart before any claim or native side effect.

    A changed revision never reuses an old AI plan or ATS baseline. Preserve the
    original checkpoint, revalidate the exact unclaimed offer, and expose fresh
    context for a new AI/ATS plan. Crash recovery resumes from the archive.
    """
    from . import cv_recovery

    with runner_lock(folder(settings)):
        if current(settings) or cv_recovery.active(settings):
            raise QueueError("Another CV handoff is active")
        receipt = read_optional(path(settings, did, "receipts")) or {}
        if (
            receipt.get("status") != "review_required"
            or receipt.get("reason") != "cv_context_changed"
        ):
            raise QueueError("Only an unclaimed context mismatch can be replanned")
        archive_path = path(settings, did, "preclaim-replans")
        archive = read_optional(archive_path)
        if archive and read_optional(path(settings, did, "preclaim-replanned")):
            raise QueueError("Preclaim replan already used; inspect repeated context changes")
        cached = archive["context"] if archive else load_context(settings, did)
        rid = cached["context"]["offer"]["request_id"]
        if receipt.get("request_id") != rid or receipt.get("dispatch_id") != did:
            raise QueueError("Preclaim receipt identity differs")
        if (
            any(path(settings, did, kind).exists() for kind in ("edits", "reviews"))
            or (settings.orchestration_directory / "worker-captures" / did).exists()
        ):
            raise QueueError("Existing CV side effects require reconciliation")
        with open_queue(settings) as q:
            request, disp, status = latest(q, rid)
            if (
                request_status(q.repo, rid) != "pending"
                or disp["id"] != did
                or status != "published"
                or disp.get("claim_nonce")
                or datetime.now(UTC) >= datetime.fromisoformat(disp["expires_at"])
            ):
                raise QueueError("Exact original pending unclaimed offer required")
        fresh = context(settings, client, rid, did, durable_cv=True)
        # All authorisation, vacancy, evidence, source and document contents must
        # still agree. Changed substantive inputs require a new scoped request.
        if {k: v for k, v in fresh.items() if k != "copy_revision"} != {
            k: v for k, v in cached["context"].items() if k != "copy_revision"
        }:
            raise QueueError("Substantive CV context changed; new scoped request required")
        if not archive:
            draft = read_json(path(settings, did, "plans"))
            validate_plan(cached, draft)
            archive = {"context": cached, "plan": draft, "receipt": receipt}
            safe_write(archive_path, archive)
        cache_context(settings, did, fresh)
        path(settings, did, "plans").unlink(missing_ok=True)
        result = record(
            settings, rid, did, "awaiting_plan", reason="fresh_revision_requires_new_ai_plan"
        )
        safe_write(path(settings, did, "preclaim-replanned"), result)
        return result


def recover_preclaims(settings, client):
    """One bounded preclaim recovery per runner pass; never blocks other offers."""
    for file in sorted((folder(settings) / "receipts").glob("*.json")):
        if not ID.fullmatch(file.stem):
            continue
        receipt = read_optional(file) or {}
        if (
            receipt.get("status") != "review_required"
            or receipt.get("reason") != "cv_context_changed"
        ):
            continue
        if path(settings, file.stem, "preclaim-replanned").exists():
            continue
        attempt = read_optional(path(settings, file.stem, "preclaim-replan-attempts")) or {}
        if attempt.get("next_attempt_at") and datetime.now(UTC) < datetime.fromisoformat(
            attempt["next_attempt_at"]
        ):
            continue
        # Persist before network reads, so an interruption also observes backoff.
        safe_write(
            path(settings, file.stem, "preclaim-replan-attempts"),
            {"next_attempt_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
        )
        return bounded(replan_preclaim, settings, client, file.stem)
    return {"status": "no_preclaim_recovery"}


def complete(queue, settings, client, did=None):
    """Runner executes edit/capture or publishes staged review. No invented ATS."""
    if did is None and not current(settings):
        recover_preclaims(settings, client)
    with runner_lock(folder(settings)):
        did = did if did is not None else current(settings)
        if not did:
            return _refresh(settings, client)
        if did not in active_dispatches(settings):
            return {"status": "no_cv_handoff", "dispatch_id": did}
        c = load_context(settings, did)["context"]
        rid = c["offer"]["request_id"]
        root = settings.orchestration_directory / "worker-captures" / did
        frozen = root / "sealed-cv-response.json"
        state = request_status(queue.repo, rid)
        if state == "completed":
            raw = read_optional(frozen)
            if not raw:
                return record(settings, rid, did, "review_required", reason="unbound_completion")
            response = OrchestrationResponse.model_validate(raw)
            if not queue.repo.db.execute(
                "SELECT 1 FROM orchestration_responses WHERE request_id=? "
                "AND response_id=? AND status='completed'",
                (rid, response.response_id),
            ).fetchone():
                return record(settings, rid, did, "review_required", reason="different_completion")
            return record(settings, rid, did, "registered", response_id=response.response_id)
        if state != "pending":
            return record(settings, rid, did, "review_required", reason="request_not_pending")
        with open_queue(settings) as q:
            _, disp, status = latest(q, rid)
        if disp["id"] != did:
            return record(settings, rid, did, "review_required", reason="fence_changed")
        nonce = disp.get("claim_nonce")
        if datetime.now(UTC) >= datetime.fromisoformat(disp["lease_expires_at"]):
            return record(settings, rid, did, "review_required", reason="lease_expired")
        if not nonce or status != "published":
            return {"status": "awaiting_cv_grant"}
        receipt = read_optional(path(settings, did, "receipts")) or {}
        if receipt.get("status") == "published":
            return {"status": "awaiting_cv_registration"}
        if (
            receipt.get("status") == "capture_ready"
            and read_optional(capture_root(settings, did, receipt) / "receipt.json")
            and not read_optional(review_path(settings, did, receipt))
        ):
            return receipt
        grant = verify_grant(settings, client, rid, did, nonce)
        if not grant:
            return {"status": "awaiting_cv_grant"}
        capture_receipt = read_optional(root / "receipt.json")
        if not capture_receipt:
            edit = read_optional(path(settings, did, "edits"))
            if not edit:
                # If interrupted after the native write but before its receipt,
                # apply rejects changed revision. Never overwrite or guess recovery.
                draft = read_json(path(settings, did, "plans"))
                edit = apply(settings, client, rid, did, nonce, draft["plan"])
                safe_write(path(settings, did, "edits"), edit)
            try:
                capture_receipt = capture(settings, client, rid, did, edit["revision"])
            except (QueueError, ProviderError, OSError, ValueError):
                record(settings, rid, did, "export_failed", reason="private_export_failed")
                raise
        review = read_optional(review_path(settings, did, receipt))
        if not review:
            if receipt.get("status") == "capture_ready":
                return receipt
            return record(
                settings,
                rid,
                did,
                "capture_ready",
                revision=capture_receipt["document_revision"],
                lease_expires_at=disp["lease_expires_at"],
            )
        recheck = receipt.get("revision_recheck", False)
        try:
            if recheck:
                raw = seal_completed(settings, client, rid, did, nonce, review, recheck=True)
            else:
                raw = seal_completed(settings, client, rid, did, nonce, review)
        except NativeRevisionChanged:
            if recheck or frozen.exists():
                return record(
                    settings, rid, did, "review_required", reason="native_revision_changed"
                )
            try:
                fresh = capture(settings, client, rid, did, None, recheck=True)
            except NativeRevisionChanged:
                return record(
                    settings, rid, did, "review_required", reason="native_revision_changed"
                )
            return record(
                settings,
                rid,
                did,
                "capture_ready",
                revision=fresh["document_revision"],
                lease_expires_at=disp["lease_expires_at"],
                revision_recheck=True,
            )
        result = publish(settings, client, rid, did, nonce, raw)
        if result["status"] not in {
            "private_response_published_and_read_back",
            "response_replayed",
        }:
            raise QueueError("CV publication not verified")
        # Wake normal importer on next pass; no second DB writer or manual import.
        return record(
            settings, rid, did, "published", response_id=raw["response_id"], row=result["row"]
        )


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
        AttributeError,
    ) as exc:
        return {"status": "blocked", "reason": type(exc).__name__}


def dispatch_status(settings, did):
    receipt = read_optional(path(settings, did, "receipts")) or {"status": "plan_staged"}
    if receipt.get("status") == "capture_ready":
        root = capture_root(settings, did, receipt)
        receipt = receipt | {
            "captured_text_path": str(root / "bytes" / "cv.txt"),
            "initial_plan_path": str(path(settings, did, "plans")),
            "context_path": str(path(settings, did, "ai-contexts")),
            "review_staged": review_path(settings, did, receipt).is_file(),
        }
    return {"dispatch_id": did, **receipt}


def status_report(settings, did=None):
    from . import cv_recovery

    if did is not None:
        if path(settings, did, "plans").is_file() or path(settings, did, "receipts").is_file():
            return dispatch_status(settings, did)
        offer = highest(settings)
        if not offer or offer["dispatch_id"] != did or offer["kind"] != "preparation":
            return {"status": "not_current_cv", "dispatch_id": did}
        return offer_status(settings, offer)

    if prior := cv_recovery.active(settings):
        return {"status": "cv_recovery_pending", "prior_dispatch_id": prior}
    active = [dispatch_status(settings, item) for item in active_dispatches(settings)]
    ready = [
        item for item in active
        if item["status"] == "capture_ready" and not item["review_staged"]
    ]
    offer = highest(settings) if len(active) < MAX_IN_FLIGHT else None
    next_context = (
        offer_status(settings, offer) if offer and offer["kind"] == "preparation" else None
    )
    if ready:
        selected = min(ready, key=lambda item: item.get("lease_expires_at", ""))
    elif next_context:
        selected = next_context
    elif active:
        selected = active[0]
    else:
        selected = {"status": "no_cv_offer"}
    return selected | {
        "active_dispatches": active, "capacity": MAX_IN_FLIGHT, "next_context": next_context
    }


def offer_status(settings, offer):
    did = offer["dispatch_id"]
    if read_optional(path(settings, did, "plans")):
        return dispatch_status(settings, did)
    cached = read_optional(path(settings, did, "contexts"))
    ready = (
        cached is not None
        and path(settings, did, "ai-contexts").is_file()
        and timedelta(0) <= datetime.now(UTC) - datetime.fromisoformat(cached["checked_at"])
        < timedelta(minutes=20)
    )
    return {
        "dispatch_id": did,
        "request_id": offer["request_id"],
        "status": "context_ready" if ready else "awaiting_context",
        "context_path": str(path(settings, did, "ai-contexts")) if ready else None,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true")
    mode.add_argument("--stage-plan", type=Path)
    mode.add_argument("--stage-review", type=Path)
    p.add_argument("--dispatch")
    args = p.parse_args()
    s = Settings()
    if args.status:
        result = status_report(s, args.dispatch)
    elif args.stage_plan:
        result = stage_plan(s, args.dispatch, read_json(args.stage_plan))
    else:
        result = stage_review(s, args.dispatch, read_json(args.stage_review))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
