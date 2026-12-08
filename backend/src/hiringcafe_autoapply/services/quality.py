"""Version-bound materials quality assessment and refinement history."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..config import Settings
from ..integrations.google_docs import read_document
from ..integrations.hiringcafe import ProviderError
from ..models.application import State, fingerprint
from ..models.materials import HostedDraft
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import QueueError
from .cv_policy import validate_materials_policy
from .materials import list_ats, load_materials
from .native_cv import EXPORT_NAMES, get_native, validate_exports, verify_project_links

PASSING = {"passed", "passed_with_warnings"}


def latest_ats(repo, app_id, version):
    reports = list_ats(repo, app_id, version)
    if not reports:
        return None, None
    entry = reports[-1]
    recorded_at = next(
        (
            event["recorded_at"]
            for event in reversed(repo.history(app_id))
            if event["action"] == "ats_result_imported"
            and event["report_fingerprint"] == entry["report_fingerprint"]
            and event["materials_version"] == version
        ),
        None,
    )
    return entry, recorded_at


def durable_evidence_review(settings, queue, app):
    """Recognise only a registered, exact durable CV review; never grant approval."""
    if not app.materials_version:
        return False
    repo = queue.repo
    digest, native = load_materials(repo, app.id, app.materials_version)
    if not isinstance(native, NativeHostedResponse):
        return False
    entry, imported = latest_ats(repo, app.id, app.materials_version)
    if not entry or not imported:
        return False
    report = entry["report"]
    if report.version < 2 or report.materials_fingerprint != digest:
        return False
    provenance = report.hybrid_review
    if not provenance or provenance.bullet_outcome != "supported":
        return False
    rows = repo.db.execute(
        "SELECT d.id,d.request_id,r.response_id,r.payload,d.payload,q.payload "
        "FROM bridge_dispatches d "
        "JOIN orchestration_responses r ON r.request_id=d.request_id "
        "JOIN orchestration_requests q ON q.request_id=d.request_id "
        "WHERE d.status='completed' AND r.status='completed' "
        "AND json_extract(q.payload,'$.application_id')=? "
        "AND json_extract(q.payload,'$.payload.preparation.request_id')=?",
        (app.id, native.source_request_id),
    )
    from ..models.orchestration import OrchestrationResponse, PreparationEnvelope
    from .cv_handoff import path, read_optional

    for did, rid, response_id, raw, dispatch_raw, request_raw in rows:
        receipt = read_optional(path(settings, did, "receipts"))
        if receipt is not None and (
            receipt.get("status") != "registered"
            or receipt.get("request_id") != rid
            or receipt.get("dispatch_id") != did
            or receipt.get("response_id") != response_id
        ):
            continue
        envelope = OrchestrationResponse.model_validate_json(raw)
        result = PreparationEnvelope.model_validate(envelope.payload)
        manifest = result.export_manifest
        if (
            envelope.response_id != response_id
            or envelope.request_id != rid
            or envelope.kind != "preparation"
            or envelope.status != "completed"
            or not manifest
            or manifest.dispatch_id != did
            or manifest.application_id != app.id
            or manifest.materials_version != app.materials_version
            or result.native_response != native.model_dump(mode="json")
            or result.ats_report != report.model_dump(mode="json")
            or manifest.ats_report_fingerprint != fingerprint(result.ats_report)
        ):
            continue
        expected = [
            line.strip() for line in native.cv_content.splitlines() if line.strip().startswith("* ")
        ]
        if not expected or [b.original for b in report.bullet_review.bullets] != expected:
            continue
        if any(b.original != b.draft for b in report.bullet_review.bullets):
            continue
        mapped = {c.text for c in native.claim_evidence}
        if not set(expected) <= mapped:
            continue
        if receipt is not None:
            return True
        # Older direct bridge imports have no durable-handoff receipt.
        # Reconcile from the authoritative registered response, not a fabricated receipt.
        if any(
            path(settings, did, kind).exists()
            for kind in ("contexts", "plans", "reviews", "receipts")
        ):
            continue
        if registered_bridge_review(
            settings, queue, app, digest, native, envelope, manifest, dispatch_raw, request_raw
        ):
            return True
    return False


def registered_bridge_review(
    settings, queue, app, digest, native, envelope, manifest, dispatch_raw, request_raw
):
    from ..models.orchestration import OrchestrationRequest
    from .bridge import check_claim

    try:
        request = OrchestrationRequest.model_validate_json(request_raw)
        dispatch = json.loads(dispatch_raw)
        if (
            request.kind != "preparation"
            or request.application_id != app.id
            or request.hiringcafe_id != app.hiringcafe_id
            or request.request_id != envelope.request_id
            or request.request_fingerprint != envelope.request_fingerprint
            or set(request.payload) != {"preparation", "expected_version"}
            or request.payload["expected_version"] + 1 != app.materials_version
            or dispatch.get("id") != manifest.dispatch_id
            or dispatch.get("request_id") != request.request_id
            or dispatch.get("request_fingerprint") != request.request_fingerprint
            or dispatch.get("worker") != "hosted-chatgpt"
            or dispatch.get("version") != 2
            or not re.fullmatch(r"[a-f0-9]{64}", dispatch.get("claim_nonce") or "")
            or app.materials_fingerprint != digest
            or manifest.document_id != native.native_document.copy_identity.document_id
            or manifest.document_revision != native.native_document.edited_revision
            or {ext: item.sha256 for ext, item in manifest.files.items()}
            != native.native_document.export_fingerprints
        ):
            return False
        check_claim(queue.repo, dispatch, envelope)
        if not any(
            event["action"] == "materials_registered"
            and event["version"] == app.materials_version
            and event["fingerprint"] == digest
            and event["source_request_id"] == native.source_request_id
            for event in queue.repo.history(app.id)
        ):
            return False
        preparation = queue.load_request(app.id, native.source_request_id)
        native.validate_against(preparation)
        validate_materials_policy(native, preparation)
        return exports_unchanged(
            queue.repo, app.id, app.materials_version, native.native_document.export_fingerprints
        )
    except (ValueError, KeyError, TypeError, AttributeError, OSError, QueueError):
        return False


def description_digest(queue, app):
    vacancy = queue.view(app)["vacancy"]
    return fingerprint(vacancy.description) if vacancy and vacancy.description else None


def exports_unchanged(repo, app_id, version, fingerprints):
    if not fingerprints:
        return True
    try:
        folder = Path(get_native(repo, app_id, version)["exports_directory"])
        for extension, digest in fingerprints.items():
            with (folder / EXPORT_NAMES[extension]).open("rb") as path:
                if hashlib.file_digest(path, "sha256").hexdigest() != digest:
                    return False
    except (OSError, QueueError, TypeError):
        return False
    return True


def quality_status(queue, app, version=None):
    version = version if version is not None else app.materials_version
    row = queue.repo.db.execute(
        "SELECT fingerprint, result FROM application_quality "
        "WHERE application_id = ? AND materials_version = ? ORDER BY id DESC LIMIT 1",
        (app.id, version),
    ).fetchone()
    if not row:
        return {"application_id": app.id, "materials_version": version, "outcome": "not_assessed"}
    result = json.loads(row[1])
    if (
        fingerprint({key: value for key, value in result.items() if key != "evaluated_at"})
        != row[0]
    ):
        raise QueueError("Stored materials quality assessment fingerprint does not match")
    latest, _ = latest_ats(queue.repo, app.id, version)
    reference = latest["report_fingerprint"] if latest else None
    expires = result["ats_expires_at"]
    if (
        version != app.materials_version
        or result["materials_fingerprint"] != app.materials_fingerprint
        or result["live_description_fingerprint"] != description_digest(queue, app)
        or result["ats_reference"] != reference
        or (latest and fingerprint(latest["report"].canonical()) != reference)
        or (expires and datetime.fromisoformat(expires) <= datetime.now(UTC))
        or (
            result["outcome"] in PASSING
            and not exports_unchanged(queue.repo, app.id, version, result["export_fingerprints"])
        )
    ):
        return result | {
            "fingerprint": row[0],
            "recorded_outcome": result["outcome"],
            "outcome": "assessment_stale",
            "blockers": [*result["blockers"], "quality_assessment_no_longer_current"],
        }
    return result | {"fingerprint": row[0]}


def quality_history(repo, app_id, version):
    return [
        json.loads(result) | {"fingerprint": digest}
        for digest, result in repo.db.execute(
            "SELECT fingerprint, result FROM application_quality "
            "WHERE application_id = ? AND materials_version = ? ORDER BY id",
            (app_id, version),
        )
    ]


def contact_issues(text, profile):
    issues = []
    expected = profile.get("email")
    emails = {email.casefold() for email in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", text)}
    if expected and emails != {expected.casefold()}:
        issues.append("contact_email_mismatch")
    phone = profile.get("phone")
    if phone:
        digit_strings = {
            re.sub(r"\D", "", value) for value in re.findall(r"\+?\d[\d(). -]{6,}\d", text)
        }
        expected_digits = re.sub(r"\D", "", phone)
        phone_numbers = {value for value in digit_strings if len(value) >= 10}
        if expected_digits not in digit_strings or phone_numbers - {expected_digits}:
            issues.append("contact_phone_mismatch")
    name = profile.get("full_name")
    if name and " ".join(name.casefold().split()) not in " ".join(text.casefold().split()):
        issues.append("contact_name_mismatch")
    return issues


def check_native(settings, queue, app, version, response, projects, profile):
    plan = get_native(queue.repo, app.id, version)
    native = response.native_document
    if (
        not plan["exports_directory"]
        or native.master_document_id != settings.google_cv_document_id
        or plan["master_document_id"] != native.master_document_id
        or plan["master_revision"] != native.master_revision
        or plan["source_fingerprint"] != native.source_fingerprint
        or plan["source_request_id"] != response.source_request_id
        or plan["copy"] != native.copy_identity.model_dump(mode="json")
    ):
        raise QueueError("Native document does not match the protected master reservation")
    exports = validate_exports(response, Path(plan["exports_directory"]))
    document = read_document(settings, native.copy_identity.document_id)
    contact_links = {
        link["locator"]
        for link in profile.get("portfolio") or []
        if link["locator"].startswith(("http://", "https://"))
    }
    return verify_project_links(
        response, exports, document, projects, required_contact_links=contact_links
    )


def evaluate_quality(
    queue,
    settings: Settings,
    app_id: int,
    version: int,
    *,
    evidence_reviewed: bool = False,
    plugin_unavailable: bool = False,
):
    repo = queue.repo
    app = repo.get(app_id)
    if app.materials_version != version:
        raise QueueError("Evaluate the current materials version")
    digest, response = load_materials(repo, app_id, version)
    request = queue.load_request(app_id, response.source_request_id)
    live_description = description_digest(queue, app)
    description = fingerprint(request.vacancy.description) if request.vacancy.description else None
    cv = fingerprint(response.cv_content) if response.cv_content else None
    entry, imported = latest_ats(repo, app_id, version)
    blockers, warnings, needs_input = [], [], []
    integrity = {"verified_project_links": None, "native_exports_verified": False}
    profile = next(
        (item.record for item in request.evidence if item.record.get("kind") == "profile"), {}
    )
    if "cv" in request.requested_materials and not response.cv_content:
        needs_input.append("missing_cv")
    if "cover_letter" in request.requested_materials and not response.cover_letter:
        needs_input.append("missing_cover_letter")
    if {q.id for q in request.questions if q.required} - {a.question_id for a in response.answers}:
        needs_input.append("missing_required_answers")
    if response.unsupported_claim_warnings:
        needs_input.append("unresolved_unsupported_claims")
    if not isinstance(response, HostedDraft) or not evidence_reviewed:
        warnings.append("evidence_review_required")
    try:
        response.validate_against(request)
        projects = validate_materials_policy(response, request)
    except (ValueError, QueueError):
        blockers.append("invalid_evidence_or_employer_content")
    else:
        if isinstance(response, NativeHostedResponse):
            try:
                verified = check_native(settings, queue, app, version, response, projects, profile)
                integrity = {"verified_project_links": verified, "native_exports_verified": True}
            except (QueueError, OSError, ProviderError):
                blockers.append("native_copy_or_export_integrity_unverified")
        elif response.cv_content:
            blockers.append("native_cv_required")
    if response.cv_content:
        if not all(profile.get(field) for field in ("full_name", "email", "phone")):
            needs_input.append("incomplete_contact_evidence")
        blockers.extend(contact_issues(response.cv_content, profile))

    report = entry["report"] if entry else None
    assessed_at = report.final_assessed_at if report else None
    reference_time = assessed_at or (datetime.fromisoformat(imported) if imported else None)
    expires = reference_time + timedelta(days=settings.ats_max_age_days) if reference_time else None
    stale = (
        not description
        or description != live_description
        or bool(expires and expires <= datetime.now(UTC))
        or bool(
            report
            and (
                report.materials_fingerprint != digest
                or report.source_request_id != request.request_id
                or report.job_description_fingerprint != description
                or report.final.source_text_fingerprint != cv
                or report.final.assessed_text_fingerprint != cv
                or (
                    isinstance(response, NativeHostedResponse)
                    and response.native_document.final_ats_fingerprint
                    != fingerprint(report.final.model_dump(mode="json"))
                )
                or entry["report_fingerprint"] != fingerprint(report.canonical())
            )
        )
    )
    if report and report.final.structure_score < settings.ats_structure_target:
        warnings.append("structure_below_advisory_target")
    if report and report.final.recommendations:
        warnings.append("ats_recommendations")
    if blockers:
        outcome = "failed"
    elif needs_input:
        outcome = "needs_candidate_input"
    elif stale and cv:
        outcome = "assessment_stale"
    elif cv and not report and plugin_unavailable:
        outcome = "plugin_unavailable"
    elif (
        (cv and (not report or not imported))
        or not evidence_reviewed
        or not isinstance(response, HostedDraft)
    ):
        outcome = "needs_review"
    else:
        outcome = "passed_with_warnings" if warnings else "passed"
    result = {
        "application_id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "materials_version": version,
        "materials_fingerprint": digest,
        "request_fingerprint": request.request_fingerprint,
        "response_fingerprint": getattr(response, "response_fingerprint", digest),
        "cv_fingerprint": cv,
        "description_fingerprint": description,
        "live_description_fingerprint": live_description,
        "export_fingerprints": (
            response.native_document.export_fingerprints
            if isinstance(response, NativeHostedResponse)
            else {}
        ),
        "ats_reference": entry["report_fingerprint"] if entry else None,
        "ats_imported_at": imported,
        "ats_time_source": "hosted" if assessed_at else "import_receipt" if imported else None,
        "ats_expires_at": expires.isoformat() if expires else None,
        "ats": report.canonical() if report else None,
        "structure_target": settings.ats_structure_target,
        "evidence_reviewed": evidence_reviewed,
        "plugin_unavailable": plugin_unavailable,
        "integrity": integrity,
        "outcome": outcome,
        "blockers": blockers
        + needs_input
        + (["ats_missing_or_unavailable"] if cv and not report else [])
        + (["ats_or_vacancy_stale"] if cv and stale else []),
        "warnings": warnings,
    }
    key = fingerprint(result)
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        current = repo.get(app_id)
        latest, _ = latest_ats(repo, app_id, version)
        if (
            current.materials_fingerprint != digest
            or (latest["report_fingerprint"] if latest else None) != result["ats_reference"]
        ):
            raise QueueError("Materials or ATS changed during evaluation; retry")
        latest_row = db.execute(
            "SELECT fingerprint FROM application_quality WHERE application_id = ? "
            "AND materials_version = ? ORDER BY id DESC LIMIT 1",
            (app_id, version),
        ).fetchone()
        if not latest_row or latest_row[0] != key:
            # Re-observing an earlier result after a different one makes it active again.
            result["evaluated_at"] = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO application_quality(application_id, materials_version, "
                "fingerprint, result) VALUES (?, ?, ?, ?)",
                (app_id, version, key, json.dumps(result)),
            )
        if outcome not in PASSING and current.state == State.APPROVED:
            repo.save(
                current.model_copy(
                    update={
                        "state": State.REVIEW,
                        "approved_version": None,
                        "approved_fingerprint": None,
                    }
                )
            )
            repo.event(app_id, "approval_invalidated_by_quality", {"materials_version": version})
    return quality_status(queue, repo.get(app_id), version)


def request_refinement(queue, app_id, limit):
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app = repo.get(app_id)
        result = quality_status(queue, app)
        if result["outcome"] not in {"passed_with_warnings", "needs_review"} or not result.get(
            "ats"
        ):
            raise QueueError(
                "Refinement requires a current ATS assessment and reviewable materials"
            )
        rows = db.execute(
            "SELECT materials_version FROM application_refinements WHERE application_id = ?",
            (app_id,),
        ).fetchall()
        versions = {row[0] for row in rows}
        if app.materials_version not in versions:
            if len(versions) >= limit:
                raise QueueError("Automated refinement limit reached")
            db.execute(
                "INSERT INTO application_refinements VALUES (?, ?, ?)",
                (app_id, app.materials_version, result["fingerprint"]),
            )
        return {
            "application_id": app_id,
            "source_materials_version": app.materials_version,
            "round": len(versions | {app.materials_version}),
            "limit": limit,
            "ats": result["ats"],
            "instructions": (
                "Use the initial and final ATS findings to identify changes supported by candidate "
                "evidence. Flag gaps. Preserve the native master layout, register a new version, "
                "and assess the exact revised CV before re-evaluating quality."
            ),
        }
