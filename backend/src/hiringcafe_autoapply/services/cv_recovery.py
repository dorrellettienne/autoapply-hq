"""Validate and recover an expired, fully reviewed durable CV capture.

This is deliberately separate from normal dispatch renewal. An unreviewed
capture, ambiguous publication, changed policy, source or candidate evidence
cannot be recovered automatically. Audit/staging are read-only externally;
only the existing runner can advance a staged intent under a fresh fence.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import Settings
from ..integrations.google_bridge import DOC, MIMES, connect_bridge
from ..models.application import PreparationRequest, State, fingerprint
from ..models.orchestration import OrchestrationRequest, PinnedExport
from ..storage.application_repository import QueueError
from . import cv_handoff as handoff
from .application_queue import STOP, SUBMISSION
from .ats_baseline import export_text, original_text
from .bridge import (
    REQUEST_TAB,
    RESPONSE_COLUMNS,
    RESPONSE_TAB,
    PreparationPolicy,
    export_slot_key,
    policy_for,
)
from .bridge import (
    publish as publish_offer,
)
from .cv_policy import validate_materials_policy
from .master_cv import read_paragraphs
from .native_cv import get_native, validate_exports, verify_project_links
from .orchestration import read_json, request_status, runner_lock, safe_write
from .worker_capture import capture
from .worker_claim import (
    check_offer,
    doc_url,
    latest,
    open_queue,
    reserved_file,
    signal_bridge,
    verify_grant,
)
from .worker_cv_finish import build_review, seal_completed
from .worker_native_edit import assert_readback, proposed
from .worker_publish import publish

ID = re.compile(r"[a-f0-9]{64}")


def require_expired(request, dispatch, status, stamp):
    if (
        request.kind != "preparation"
        or status not in {"published", "review_required"}
        or dispatch["version"] != 2
        or dispatch["worker"] != "hosted-chatgpt"
        or not dispatch.get("claim_nonce")
        or not datetime.fromisoformat(dispatch["lease_expires_at"])
        <= stamp
        < datetime.fromisoformat(dispatch["expires_at"])
        or dispatch["fence"] < 1
        or request.payload.get("export_capture")
        or request.payload.get("export_recovery")
        or "typed_recovery" in request.payload
    ):
        raise QueueError(
            "Recovery requires an expired first or subsequent lease and a live request"
        )


def verify_bytes(root, captured):
    """Validate frozen local bytes against their exact original pinned manifest."""
    if root.is_symlink() or (root / "capture.json").is_symlink():
        raise QueueError("Recovery capture may not be a symlink")
    if set(captured["files"]) != set(MIMES):
        raise QueueError("Incomplete captured export manifest")
    result = {}
    for ext, mime in MIMES.items():
        file = root / f"cv.{ext}"
        if (
            file.is_symlink()
            or not file.is_file()
            or not 0 < file.stat().st_size <= 10 * 1024 * 1024
        ):
            raise QueueError("Missing or invalid frozen CV export")
        data = file.read_bytes()
        item = PinnedExport.model_validate(captured["files"][ext])
        if (
            item.mime_type != mime
            or item.size != len(data)
            or item.sha256 != hashlib.sha256(data).hexdigest()
        ):
            raise QueueError("Frozen CV export differs from pinned manifest")
        result[ext] = data
    meta = read_json(root / "capture.json")
    expected = {
        "document_id": captured["document_id"],
        "revision": captured["document_revision"],
        "sha256": {ext: item["sha256"] for ext, item in captured["files"].items()},
    }
    if meta != expected:
        raise QueueError("Frozen capture provenance differs")
    return result


def verify_no_publication(queue, client, dispatch):
    client.check()
    client.check_header(RESPONSE_TAB, RESPONSE_COLUMNS)
    if any(
        len(row) > 10 and row[10] == dispatch["id"] for row in client.values(RESPONSE_TAB, "A2:M")
    ):
        raise QueueError("Prior response row exists; reconcile publication instead")
    slot = reserved_file(queue.repo, fingerprint(["response-slot", dispatch["id"]]))
    if slot in client.forbidden:
        raise QueueError("Prior response slot is protected")
    client.private(slot, DOC, in_folder=True)
    body = json.loads(client.text(slot))
    offer = dispatch | {"claim_nonce": None, "lease_expires_at": dispatch["expires_at"]}
    if body != {"dispatch": offer, "claim_nonce": dispatch["claim_nonce"]}:
        raise QueueError("Prior response publication is ambiguous; do not retry")


def verify_policy_expansion(repo, previous_id, current_id):
    """Only a strict evidence expansion with unchanged application and resource scope."""
    old = repo.db.execute(
        "SELECT payload FROM bridge_policies WHERE id=? AND active=0", (previous_id,)
    ).fetchone()
    new = repo.db.execute(
        "SELECT payload FROM bridge_policies WHERE id=? AND active=1", (current_id,)
    ).fetchone()
    if not old or not new:
        raise QueueError("Reissue requires the exact superseded and active policies")
    before, after = (PreparationPolicy.model_validate_json(row[0]) for row in (old, new))
    if (
        before.model_dump(exclude={"evidence_ids", "approval_reference"})
        != after.model_dump(exclude={"evidence_ids", "approval_reference"})
        or not set(before.evidence_ids) < set(after.evidence_ids)
        or before.approval_reference == after.approval_reference
    ):
        raise QueueError("Reissue requires an authorised evidence-only expansion")
    return after


def verify_source(
    queue,
    settings,
    client,
    did,
    *,
    stamp=None,
    require_review=True,
    successor=None,
    policy_reissue=False,
):
    stamp = stamp or datetime.now(UTC)
    if not ID.fullmatch(did):
        raise QueueError("Exact prior dispatch required")
    cached = handoff.load_context(settings, did)
    c = cached["context"]
    rid = c["offer"]["request_id"]
    if c["offer"]["dispatch_id"] != did or request_status(queue.repo, rid) != "pending":
        raise QueueError("Original request is not pending")
    request, dispatch, status = latest(queue, rid)
    if successor is not None:
        if dispatch["id"] != successor or dispatch["request_id"] != rid:
            raise QueueError("Recovery successor is not the exact latest fence")
        old = queue.repo.db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE id=? AND request_id=?",
            (did, rid),
        ).fetchone()
        if not old or old[1] != "expired":
            raise QueueError("Original expired fence was not preserved")
        if dispatch["fence"] != json.loads(old[0])["fence"] + 1:
            raise QueueError("Recovery successor is not the next fence")
        dispatch, status = json.loads(old[0]), "published"
    elif dispatch["id"] != did:
        raise QueueError("Original dispatch is no longer latest")
    require_expired(request, dispatch, status, stamp)
    policy_id, _ = policy_for(queue, settings, request)
    if policy_reissue:
        if require_review or successor is not None or c["policy_id"] != dispatch["policy_id"]:
            raise QueueError("Reissue requires the original unreviewed capture")
        verify_policy_expansion(queue.repo, dispatch["policy_id"], policy_id)
    elif dispatch["policy_id"] != policy_id or c["policy_id"] != policy_id:
        raise QueueError("Recovery cannot broaden or change preparation policy")
    app = queue.repo.get(request.application_id)
    if (
        app.state in STOP | SUBMISSION | {State.APPROVED, State.FAILED}
        or app.approved_version is not None
        or app.history_status != "clear"
        or (app.materials_version or 0) != request.payload["expected_version"]
        or c["preparation"] != request.payload["preparation"]
    ):
        raise QueueError("Application or immutable preparation evidence changed")
    preparation = PreparationRequest.model_validate(c["preparation"])
    if preparation.requested_materials != ["cv"] or preparation.questions:
        raise QueueError("Recovery supports ordinary CV-only requests")
    # Require the same active evidence content, not just the same permitted IDs.
    if (
        queue.candidates.evidence([e.id for e in preparation.evidence])
        != c["preparation"]["evidence"]
    ):
        raise QueueError("Candidate evidence changed; review required")
    native = get_native(queue.repo, app.id, request.payload["expected_version"] + 1)
    if native != c["native_plan"] or not native["copy"]:
        raise QueueError("Original native reservation changed")
    receipt = handoff.read_optional(handoff.path(settings, did, "receipts"))
    if not receipt or receipt.get("status") not in {"capture_ready", "review_required"}:
        raise QueueError("No recoverable captured CV checkpoint")
    if receipt["status"] == "review_required" and receipt.get("reason") != "lease_expired":
        raise QueueError("Original review blocker is not a simple lease expiry")
    if receipt["dispatch_id"] != did or receipt["request_id"] != rid:
        raise QueueError("Checkpoint belongs to another request")
    root = settings.orchestration_directory / "worker-captures" / did
    if (root / "sealed-cv-response.json").exists():
        raise QueueError("Sealed response exists; reconcile its publication instead")
    captured = read_json(root / "receipt.json")
    edit = read_json(handoff.path(settings, did, "edits"))
    if (
        captured["dispatch_id"] != did
        or captured["application_id"] != app.id
        or captured["materials_version"] != request.payload["expected_version"] + 1
        or captured["document_id"] != native["copy"]["document_id"]
        or captured["document_revision"] != edit["revision"]
    ):
        raise QueueError("Capture differs from original reservation or edit receipt")
    blobs = verify_bytes(root / "bytes", captured)
    for ext, item in captured["files"].items():
        if reserved_file(queue.repo, export_slot_key(did, ext)) != item["file_id"]:
            raise QueueError("Old export slot identity differs")
        if client.pinned_export(PinnedExport.model_validate(item)) != blobs[ext]:
            raise QueueError("Old pinned CV bytes changed")
    identifier = captured["document_id"]
    if identifier in client.forbidden:
        raise QueueError("Recovery document is protected")
    client.private(identifier, DOC, in_folder=True)
    document = client.document(identifier)
    if document.get("documentId") != identifier or document.get("revisionId") != edit["revision"]:
        raise QueueError("Captured native document changed")
    initial = read_json(handoff.path(settings, did, "plans"))
    handoff.validate_plan(cached, initial)
    _, expected, repo = proposed(
        c["copy_rows"], initial["plan"], {e.id for e in preparation.evidence}
    )
    assert_readback(c["copy_rows"], read_paragraphs(document), expected, repo)
    version = c.get("ats_version", 2)
    baseline = original_text(settings, version, native["source_fingerprint"], client=client)
    if baseline != c["original_text"]:
        raise QueueError("Original ATS baseline changed")
    verify_no_publication(queue, client, dispatch)
    review = handoff.read_optional(handoff.path(settings, did, "reviews"))
    if policy_reissue:
        if review:
            raise QueueError("Existing completed review requires separate reconciliation")
        body = {
            "request_id": rid,
            "dispatch_id": did,
            "application_id": app.id,
            "previous_policy_id": dispatch["policy_id"],
            "policy_id": policy_id,
            "context_fingerprint": cached["context_fingerprint"],
            "capture_fingerprint": fingerprint(captured),
            "reservation_fingerprint": fingerprint(native),
            "revision": edit["revision"],
        }
        return {
            "status": "unreviewed_reissue_verified",
            "permit": body,
            "permit_fingerprint": fingerprint(body),
        }
    if not review:
        if require_review:
            raise QueueError("Completed evidence and ATS review required before recovery")
        body = {
            "version": 1,
            "request_id": rid,
            "dispatch_id": did,
            "application_id": app.id,
            "policy_id": policy_id,
            "context_fingerprint": cached["context_fingerprint"],
            "capture_fingerprint": fingerprint(captured),
            "revision": edit["revision"],
        }
        return {
            "status": "capture_verified_review_missing",
            "permit": body,
            "permit_fingerprint": fingerprint(body),
        }
    for key in ("initial_structure_result", "initial_assessed_at", "keyword_terms"):
        if review.get(key) != initial[key]:
            raise QueueError("Recovery review changed the original assessment")
    if not datetime.fromisoformat(review["final_assessed_at"]) < datetime.fromisoformat(
        dispatch["lease_expires_at"]
    ):
        raise QueueError("Prior final review was not completed within the original lease")
    native_response, report = build_review(
        preparation,
        native,
        {"revision": edit["revision"]},
        captured["files"],
        baseline,
        export_text(blobs["txt"]),
        review,
        ats_version=version,
    )
    projects = validate_materials_policy(native_response, preparation)
    exports = validate_exports(native_response, root / "bytes")
    profile = next(e.record for e in preparation.evidence if e.id == "profile")
    contacts = {
        v["locator"]
        for v in profile.get("portfolio", [])
        if v["locator"].startswith(("https://", "http://"))
    }
    verify_project_links(
        native_response, exports, document, projects, required_contact_links=contacts
    )
    # The permit binds the entire prior context and complete validated review.
    body = {
        "version": 1,
        "request_id": rid,
        "dispatch_id": did,
        "application_id": app.id,
        "policy_id": policy_id,
        "context_fingerprint": cached["context_fingerprint"],
        "capture_fingerprint": fingerprint(captured),
        "review_fingerprint": fingerprint(review),
        "ats_fingerprint": fingerprint(report.canonical()),
        "revision": edit["revision"],
    }
    return {
        "status": "reviewed_capture_verified",
        "permit": body,
        "permit_fingerprint": fingerprint(body),
    }


def reissue_verified(queue, settings, client, did):
    """Exclusive runner-lock caller only. Archive the old copy, issue fresh work.

    No old quality results are inherited; normal new copy/claim/ATS gates apply.
    The old native file, exports, context, request and dispatch remain intact.
    """
    from .application_browser import latest_observation
    from .private_preparation import preparation_blocker

    verified = verify_source(
        queue, settings, client, did, require_review=False, policy_reissue=True
    )
    permit = verified["permit"]
    rid = permit["request_id"]
    db = queue.repo.db
    stamp = datetime.now(UTC)
    with db:
        db.execute("BEGIN IMMEDIATE")
        request, dispatch, status = latest(queue, rid)
        require_expired(request, dispatch, status, stamp)
        if dispatch["id"] != did or dispatch["policy_id"] != permit["previous_policy_id"]:
            raise QueueError("Reissue dispatch changed")
        policy_id, policy = policy_for(queue, settings, request)
        if policy_id != permit["policy_id"]:
            raise QueueError("Reissue policy changed")
        verify_policy_expansion(queue.repo, dispatch["policy_id"], policy_id)
        app = queue.repo.get(request.application_id)
        view = queue.view(app)
        if (
            app.state in STOP | SUBMISSION | {State.APPROVED, State.FAILED}
            or app.approved_version is not None
            or app.history_status != "clear"
            or [issue for issue in view["issues"] if issue != "vacancy_unknown"]
            or preparation_blocker(view, latest_observation(queue.repo, app.id))
        ):
            raise QueueError("Reissue application no longer eligible")
        version = request.payload["expected_version"] + 1
        old = PreparationRequest.model_validate(request.payload["preparation"])
        native = get_native(queue.repo, app.id, version)
        if (
            (app.materials_version or 0) != version - 1
            or native["source_request_id"] != old.request_id
            or fingerprint(native) != permit["reservation_fingerprint"]
            or db.execute(
                "SELECT 1 FROM application_materials WHERE application_id=? AND version=?",
                (app.id, version),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM orchestration_responses WHERE request_id=?", (rid,)
            ).fetchone()
        ):
            raise QueueError("Reissue reservation or response changed")
        for (raw,) in db.execute("SELECT payload FROM orchestration_requests"):
            other = OrchestrationRequest.model_validate_json(raw)
            if (
                other.kind == "preparation"
                and other.application_id == app.id
                and other.request_id != rid
                and other.payload.get("expected_version") == version - 1
                and request_status(queue.repo, other.request_id) != "superseded"
            ):
                raise QueueError("Another preparation owns this materials version")
        # Rebuild exactly the original request with the newly authorised evidence.
        # Check the old evidence is byte-for-byte unchanged before extending it.
        evidence = queue.candidates.evidence(policy.evidence_ids)
        prior = {item.id: item.model_dump(mode="json") for item in old.evidence}
        if {e["id"]: e for e in evidence if e["id"] in prior} != prior:
            raise QueueError("Original evidence changed")
        body = old.model_dump(mode="json", exclude={"request_id", "request_fingerprint"})
        body["evidence"] = evidence
        body["candidate_fingerprint"] = queue.candidates.fingerprint
        if body.get("hosted_instructions") is None:
            body.pop("hosted_instructions", None)
        digest = fingerprint(body)
        prepared = PreparationRequest.model_validate(
            body | {"request_id": digest, "request_fingerprint": digest}
        )
        payload = {"preparation": prepared.model_dump(mode="json"), "expected_version": version - 1}
        values = {
            "version": 1,
            "kind": "preparation",
            "application_id": app.id,
            "hiringcafe_id": app.hiringcafe_id,
            "payload": payload,
        }
        new_id = fingerprint(values)
        successor = OrchestrationRequest(
            **values, request_id=new_id, request_fingerprint=new_id, created_at=stamp
        )
        if (
            new_id == rid
            or db.execute(
                "SELECT 1 FROM orchestration_requests WHERE request_id=?", (new_id,)
            ).fetchone()
        ):
            raise QueueError("Reissue must have a distinct unused identity")
        reason = (
            "Evidence-only policy expansion; unreviewed capture archived; "
            + verified["permit_fingerprint"]
        )
        db.execute(
            "INSERT INTO retired_native_reservations VALUES (?,?,?,?,?,?,?)",
            (rid, old.request_id, app.id, version, json.dumps(native), stamp.isoformat(), reason),
        )
        db.execute("UPDATE bridge_dispatches SET status='superseded' WHERE request_id=?", (rid,))
        db.execute(
            "DELETE FROM application_native_cvs WHERE application_id=? AND materials_version=?",
            (app.id, version),
        )
        db.execute(
            "INSERT INTO application_requests VALUES (?,?,?)",
            (digest, app.id, prepared.model_dump_json()),
        )
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)", (new_id, successor.model_dump_json())
        )
        queue.repo.event(
            app.id,
            "preparation_policy_reissued",
            {
                "prior_request_id": rid,
                "request_id": new_id,
                "policy_id": policy_id,
                "permit_fingerprint": verified["permit_fingerprint"],
                "evidence_ids": sorted(policy.evidence_ids),
                "submission_authorised": False,
            },
        )
    # SQLite is authoritative. The outbox is a projection, not another writer.
    safe_write(
        settings.orchestration_directory / "outbox" / f"{new_id}.json",
        successor.model_dump(mode="json"),
    )
    return {
        "status": "fresh_preparation_queued",
        "application_id": app.id,
        "prior_request_id": rid,
        "request_id": new_id,
        "policy_id": policy_id,
    }


def clone_frozen_capture(source, target, captured):
    """Rebind exact bytes to a new local directory, never overwrite a capture."""
    blobs = verify_bytes(source, captured)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as temp:
            stage = Path(temp) / "capture"
            stage.mkdir()
            for ext, data in blobs.items():
                (stage / f"cv.{ext}").write_bytes(data)
            safe_write(stage / "capture.json", read_json(source / "capture.json"))
            stage.rename(target)
    if verify_bytes(target, captured) != blobs:
        raise QueueError("Recovery destination conflicts with original frozen bytes")
    return {"status": "frozen_capture_reused", "files": sorted(blobs)}


def journal_path(settings, did):
    if not ID.fullmatch(did):
        raise QueueError("Exact recovery dispatch required")
    return settings.orchestration_directory / "cv-recovery" / "intents" / f"{did}.json"


def active(settings):
    for p in sorted((settings.orchestration_directory / "cv-recovery" / "intents").glob("*.json")):
        if p.is_symlink() or not p.is_file() or not ID.fullmatch(p.stem):
            continue
        entry = read_json(p)
        if entry.get("status") not in {"registered", "review_required", "handed_off"}:
            return p.stem
    return None


def stage(settings, did, verified, *, allow_missing_review=False):
    """Persist a validated review intent, never create a new lease here."""
    if verified.get("status") != "reviewed_capture_verified" and not (
        allow_missing_review
        and verified.get("status") == "capture_verified_review_missing"
        and isinstance(verified.get("permit"), dict)
    ):
        raise QueueError("Recovery requires a complete verified quality review")
    permit = verified["permit"]
    if permit["dispatch_id"] != did or fingerprint(permit) != verified["permit_fingerprint"]:
        raise QueueError("Recovery permit identity differs")
    with (
        runner_lock(handoff.folder(settings)),
        runner_lock(settings.orchestration_directory / "cv-recovery"),
    ):
        target = journal_path(settings, did)
        if target.is_symlink():
            raise QueueError("Recovery intent cannot be a symlink")
        if target.exists():
            prior = read_json(target)
            if prior["verified"] != verified:
                raise QueueError("Existing recovery intent differs")
            return {"status": "recovery_already_staged", "dispatch_id": did}
        if active(settings) or handoff.current(settings):
            raise QueueError("Another CV handoff is active")
        safe_write(target, {"status": "staged", "verified": verified, "successor": None})
        signal_bridge(settings, permit["request_id"], did, "claim")
        return {"status": "recovery_staged", "dispatch_id": did}


def reserve_reviewed_fence(repo, request, old, verified, remote_next_row, stamp):
    """Atomically reserve one new unclaimed fence, preserving the old payload.

    Only the runner calls this after fresh verify_source. Normal bridge renewal
    continues to refuse expired preparation leases. No nonce or active lease
    is created by this function.
    """
    permit = verified["permit"]
    if (
        verified.get("status")
        not in {"reviewed_capture_verified", "capture_verified_review_missing"}
        or fingerprint(permit) != verified["permit_fingerprint"]
        or permit["request_id"] != request.request_id
        or permit["dispatch_id"] != old["id"]
        or permit["policy_id"] != old["policy_id"]
        or permit["application_id"] != request.application_id
        or old["request_fingerprint"] != request.request_fingerprint
    ):
        raise QueueError("Recovery permit does not bind the original fence")
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1",
            (request.request_id,),
        ).fetchone()
        if not saved or json.loads(saved[0]) != old:
            raise QueueError("Latest fence changed before recovery reservation")
        require_expired(request, old, saved[1], stamp)
        if request_status(repo, request.request_id) != "pending":
            raise QueueError("Original request no longer pending")
        policy = db.execute(
            "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if (
            not policy
            or policy[0] != permit["policy_id"]
            or datetime.fromisoformat(json.loads(policy[1])["expires_at"]) <= stamp
        ):
            raise QueueError("Recovery policy changed or expired")
        row = max(
            remote_next_row,
            db.execute("SELECT coalesce(max(sheet_row),1)+1 FROM bridge_dispatches").fetchone()[0],
        )
        values = {
            "version": 2,
            "request_id": request.request_id,
            "request_fingerprint": request.request_fingerprint,
            "fence": old["fence"] + 1,
            "worker": "hosted-chatgpt",
            "policy_id": permit["policy_id"],
            "row": row,
            "expires_at": old["expires_at"],
            "lease_expires_at": old["expires_at"],
            "claim_nonce": None,
        }
        values["id"] = fingerprint(values)
        if (
            db.execute(
                "UPDATE bridge_dispatches SET status='expired' "
                "WHERE id=? AND status=? AND payload=?",
                (old["id"], saved[1], saved[0]),
            ).rowcount
            != 1
        ):
            raise QueueError("Original fence changed during reservation")
        db.execute(
            "INSERT INTO bridge_dispatches VALUES (?,?,?,?,?,?)",
            (
                values["id"],
                request.request_id,
                values["fence"],
                row,
                "reserved",
                json.dumps(values),
            ),
        )
    return values


def advance(queue, settings, client):
    """Sole-runner continuation. Reuse review and bytes, not an expired grant."""
    with runner_lock(settings.orchestration_directory / "cv-recovery"):
        did = active(settings)
        if not did:
            return {"status": "no_cv_recovery"}
        target = journal_path(settings, did)
        entry = read_json(target)
        active_handoff = handoff.current(settings)
        if active_handoff:
            if (
                active_handoff == entry.get("successor")
                and entry["verified"]["status"] == "capture_verified_review_missing"
                and (
                    handoff.read_optional(handoff.path(settings, active_handoff, "receipts")) or {}
                ).get("status")
                == "capture_ready"
            ):
                entry.update(status="handed_off")
                safe_write(target, entry)
                return {"status": "capture_ready", "dispatch_id": active_handoff}
            raise QueueError("Another durable CV is active")
        verified = entry["verified"]
        permit = verified["permit"]
        rid = permit["request_id"]
        successor = entry["successor"]
        state = request_status(queue.repo, rid)
        if state == "completed":
            frozen = (
                settings.orchestration_directory
                / "worker-captures"
                / str(successor)
                / "sealed-cv-response.json"
            )
            response = read_json(frozen) if successor and frozen.is_file() else None
            if (
                not response
                or not queue.repo.db.execute(
                    "SELECT 1 FROM orchestration_responses WHERE request_id=? AND response_id=? "
                    "AND status='completed'",
                    (rid, response["response_id"]),
                ).fetchone()
            ):
                raise QueueError("Recovery completed through an unrecognised response")
            entry.update(status="registered", response_id=response["response_id"])
            safe_write(target, entry)
            return {
                "status": "registered",
                "dispatch_id": successor,
                "response_id": response["response_id"],
            }
        if state != "pending":
            raise QueueError("Recovery request no longer pending")
        request, disp, status = latest(queue, rid)
        if successor is None and disp["id"] != did:
            # Reservation and intent are separate durable writes. After an
            # ambiguous interruption fail closed rather than adopt any new fence.
            raise QueueError("Recovery reservation outcome requires reconciliation")
        missing_review = verified["status"] == "capture_verified_review_missing"
        fresh = verify_source(
            queue, settings, client, did, successor=successor, require_review=not missing_review
        )
        if fresh != verified:
            raise QueueError("Recovery source or review changed")
        if successor is None:
            disp = reserve_reviewed_fence(
                queue.repo,
                request,
                disp,
                fresh,
                len(client.values(REQUEST_TAB, "A:A")) + 1,
                datetime.now(UTC),
            )
            successor = disp["id"]
            entry.update(successor=successor, status="fence_reserved")
            safe_write(target, entry)
            status = "reserved"
        if disp["id"] != successor or datetime.now(UTC) >= datetime.fromisoformat(
            disp["lease_expires_at"]
        ):
            raise QueueError("Recovery fence changed or expired")
        if status == "reserved" and not disp.get("claim_nonce"):
            publish_offer(queue, settings, client, request, "hosted-chatgpt", hourly=True)
            return {"status": "recovery_offer_published", "dispatch_id": successor}
        if not disp.get("claim_nonce"):
            slot = reserved_file(queue.repo, fingerprint(["response-slot", successor]))
            client.private(slot, DOC, in_folder=True)
            content = client.text(slot).strip()
            if content:
                claim = json.loads(content)
                nonce = claim.get("claim_nonce")
                if (
                    not isinstance(nonce, str)
                    or not ID.fullmatch(nonce)
                    or claim != {"dispatch": disp, "claim_nonce": nonce}
                ):
                    raise QueueError("Recovery claim slot conflicts")
                return {"status": "recovery_awaiting_grant", "dispatch_id": successor}
            check_offer(settings, client, rid, successor, claim=True)
            return {"status": "recovery_claim_written", "dispatch_id": successor}
        if status != "published":
            return {"status": "recovery_awaiting_grant", "dispatch_id": successor}
        nonce = disp["claim_nonce"]
        grant = verify_grant(settings, client, rid, successor, nonce)
        if not grant or grant["status"] != "lease_verified":
            return {"status": "recovery_awaiting_grant", "dispatch_id": successor}
        if entry["status"] == "published":
            return {"status": "recovery_awaiting_registration", "dispatch_id": successor}
        old_root = settings.orchestration_directory / "worker-captures" / did
        new_root = settings.orchestration_directory / "worker-captures" / successor
        captured = read_json(old_root / "receipt.json")
        clone_frozen_capture(old_root / "bytes", new_root / "bytes", captured)
        # Bind original baseline and evidence to new fence. Do not modify old
        # plan or review or write native document content during recovery.
        old_context = handoff.load_context(settings, did)
        payload_id = reserved_file(queue.repo, fingerprint(["payload", successor]))
        response_id = reserved_file(queue.repo, fingerprint(["response-slot", successor]))
        c = old_context["context"] | {
            "offer": old_context["context"]["offer"]
            | {
                "dispatch_id": successor,
                "fence": disp["fence"],
                "sheet_row": disp["row"],
                "payload_document_url": doc_url(payload_id),
                "response_document_url": doc_url(response_id),
                "response_file_id": response_id,
                "expires_at": disp["expires_at"],
            }
        }
        new_context = {
            "context": c,
            "context_fingerprint": handoff.context_digest(c),
            "checked_at": old_context["checked_at"],
        }
        cache = handoff.path(settings, successor, "contexts")
        if cache.exists() and read_json(cache) != new_context:
            raise QueueError("Recovery context conflicts with another preparation")
        if not cache.exists():
            safe_write(cache, new_context)
        capture(settings, client, rid, successor, captured["document_revision"])
        if missing_review:
            # Continue the captured checkpoint under a fresh verified grant.
            # No native write, inherited final review, approval or submission.
            old_plan = read_json(handoff.path(settings, did, "plans"))
            safe_write(
                handoff.path(settings, successor, "edits"),
                read_json(handoff.path(settings, did, "edits")),
            )
            ai = read_json(handoff.path(settings, did, "ai-contexts"))
            safe_write(
                handoff.path(settings, successor, "ai-contexts"),
                ai
                | {"context_fingerprint": new_context["context_fingerprint"], "offer": c["offer"]},
            )
            handoff.record(
                settings,
                rid,
                successor,
                "capture_ready",
                revision=captured["document_revision"],
                lease_expires_at=disp["lease_expires_at"],
            )
            # Publish the plan last: current() must never observe a half handoff.
            safe_write(
                handoff.path(settings, successor, "plans"),
                old_plan | {"context_fingerprint": new_context["context_fingerprint"]},
            )
            entry.update(status="handed_off")
            safe_write(target, entry)
            return {"status": "capture_ready", "dispatch_id": successor}
        review = read_json(handoff.path(settings, did, "reviews"))
        raw = seal_completed(settings, client, rid, successor, nonce, review)
        result = publish(settings, client, rid, successor, nonce, raw)
        if result["status"] not in {
            "private_response_published_and_read_back",
            "response_replayed",
        }:
            raise QueueError("Recovery publication not verified")
        entry.update(status="published", response_id=raw["response_id"], row=result["row"])
        safe_write(target, entry)
        return {
            "status": "recovery_published",
            "dispatch_id": successor,
            "response_id": raw["response_id"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dispatch", required=True)
    parser.add_argument("--stage-reviewed", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    with runner_lock(settings.orchestration_directory / "cv-recovery-audit"):
        with open_queue(settings) as queue, connect_bridge(settings) as client:
            result = verify_source(
                queue, settings, client, args.dispatch, require_review=args.stage_reviewed
            )
        safe_write(
            settings.orchestration_directory / "cv-recovery-audit" / f"{args.dispatch}.json", result
        )
    if args.stage_reviewed:
        result = stage(settings, args.dispatch, result)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
