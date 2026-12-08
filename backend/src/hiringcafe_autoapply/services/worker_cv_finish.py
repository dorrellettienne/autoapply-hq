"""Deterministically seal a reviewed ordinary native CV; never invent AI results."""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..integrations.google_bridge import DOC, connect_bridge
from ..integrations.google_docs import read_master_cv
from ..models.application import PreparationRequest, fingerprint
from ..models.materials import ATSReport
from ..models.native_cv import NativeHostedDraft, seal_native
from ..models.orchestration import ExportManifest, OrchestrationResponse, PinnedExport
from ..storage.application_repository import QueueError
from .ats_baseline import original_text
from .cv_policy import validate_materials_policy
from .hybrid_ats import build_stage, validate_hybrid
from .master_cv import master_source
from .native_cv import get_native, validate_exports, verify_project_links
from .orchestration import read_json, runner_lock, safe_write
from .worker_capture import NativeRevisionChanged, authorised_capture
from .worker_claim import latest, open_queue, verify_grant
from .worker_publish import publish

ID = re.compile(r"[a-f0-9]{64}")
REVIEW_FIELDS = {
    "initial_structure_result",
    "final_structure_result",
    "initial_assessed_at",
    "final_assessed_at",
    "keyword_terms",
    "claim_evidence",
    "bullets",
    "common_issues",
    "bullet_outcome",
}


def build_review(preparation, native_plan, scope, files, original, cv, review, *, ats_version=2):
    if ats_version not in {2, 3}:
        raise QueueError("Unknown hybrid ATS extraction version")
    if not isinstance(review, dict) or set(review) != REVIEW_FIELDS:
        raise QueueError("Expected exact completed AI review fields")
    if review["bullet_outcome"] != "supported":
        raise QueueError("AI review requires reconciliation")
    if not isinstance(review["bullets"], list) or not review["bullets"]:
        raise QueueError("Separate final bullet review required")
    expected = [line.strip() for line in cv.splitlines() if line.strip().startswith("* ")]
    if not expected or [item.get("original") for item in review["bullets"]] != expected:
        raise QueueError("Review every exact final substantive bullet in CV order")
    if any(item.get("draft") != item["original"] for item in review["bullets"]):
        raise QueueError("Do not revise frozen CV text in the review")
    mapped = {item.get("text") for item in review["claim_evidence"]}
    if not set(expected) <= mapped:
        raise QueueError("Each final CV bullet requires an evidence mapping")
    terms = review["keyword_terms"]
    a = build_stage(
        preparation.vacancy.description, original, terms, review["initial_structure_result"],
        preparation.vacancy.title,
    )
    b = build_stage(
        preparation.vacancy.description, cv, terms, review["final_structure_result"],
        preparation.vacancy.title,
    )
    native = seal_native(
        NativeHostedDraft(
            source_request_id=preparation.request_id,
            cv_content=cv,
            evidence_ids=[e.id for e in preparation.evidence],
            claim_evidence=review["claim_evidence"],
            native_document={
                "master_document_id": native_plan["master_document_id"],
                "master_revision": native_plan["master_revision"],
                "source_fingerprint": native_plan["source_fingerprint"],
                "copy_identity": native_plan["copy"],
                "edited_revision": scope["revision"],
                "export_fingerprints": {k: v["sha256"] for k, v in files.items()},
                "final_ats_fingerprint": fingerprint(b["stage"]),
            },
        )
    )
    native.validate_against(preparation)
    scores = [item["score"] for item in review["bullets"]]
    if not all(type(score) in {int, float} and 0 <= score <= 100 for score in scores):
        raise QueueError("Actual review scores required")
    report = ATSReport.model_validate(
        {
            "version": ats_version,
            "provider": "hybrid_ats",
            "source_request_id": preparation.request_id,
            "job_description_fingerprint": fingerprint(preparation.vacancy.description),
            "materials_fingerprint": fingerprint(native.model_dump(mode="json")),
            "initial": a["stage"],
            "final": b["stage"],
            "bullet_review": {
                "average_score": sum(scores) / len(scores),
                "common_issues": review["common_issues"],
                "formula": "Separate ChatGPT self-review: relevance 30, evidence fidelity 40, "
                "specificity 15, clarity 15.",
                "bullets": review["bullets"],
            },
            "initial_assessed_at": review["initial_assessed_at"],
            "final_assessed_at": review["final_assessed_at"],
            "hybrid_review": {
                "structure_provider": "ats_resume_checker",
                "keyword_provider": "python_exact_terms_v1",
                "bullet_provider": "chatgpt_structured_self_review",
                "review_mode": "non_independent",
                "keyword_terms": terms,
                "reviewed_text_fingerprint": fingerprint(cv),
                "bullet_outcome": "supported",
                "initial_structure_receipt": a["structure_receipt"],
                "final_structure_receipt": b["structure_receipt"],
                "initial_structure_result": review["initial_structure_result"],
                "final_structure_result": review["final_structure_result"],
            },
        }
    )
    validate_hybrid(report, preparation, cv, original)
    return native, report


def seal_completed(settings, client, rid, did, nonce, review, *, recheck=False):
    grant = verify_grant(settings, client, rid, did, nonce)
    if not grant or grant["status"] != "lease_verified":
        raise QueueError("Verified CV lease required")
    root = settings.orchestration_directory / "worker-captures" / did
    captured = root / "revision-recheck" if recheck else root
    capture = read_json(captured / "receipt.json")
    scope = authorised_capture(settings, rid, did, capture["document_revision"])
    files = capture["files"]
    if (
        capture["dispatch_id"] != did
        or capture["document_id"] != scope["document_id"]
        or capture["materials_version"] != scope["materials_version"]
        or capture["application_id"] != scope["application_id"]
        or {ext: v["file_id"] for ext, v in files.items()} != scope["slots"]
    ):
        raise QueueError("Capture receipt scope differs")
    with open_queue(settings) as queue:
        request, dispatch, status = latest(queue, rid)
        if status != "published" or dispatch != grant["dispatch"]:
            raise QueueError("CV grant changed")
        preparation = PreparationRequest.model_validate(request.payload["preparation"])
        plan = get_native(queue.repo, request.application_id, scope["materials_version"])
    master = read_master_cv(settings)
    if master_source(master)["fingerprint"] != plan["source_fingerprint"]:
        raise QueueError("Original master changed")
    from .cv_handoff import load_context, path, read_optional

    cached = read_optional(path(settings, did, "contexts"))
    ats_version = load_context(settings, did)["context"].get("ats_version", 2) if cached else 2
    original = original_text(
        settings, ats_version, plan["source_fingerprint"], client=client, master=master
    )
    if cached and original != cached["context"]["original_text"]:
        raise QueueError("Original ATS extraction changed since initial assessment")
    folder = captured / "bytes"
    cv = (folder / "cv.txt").read_bytes().decode("utf-8-sig").strip().replace("\r\n", "\n")
    native, report = build_review(
        preparation, plan, scope, files, original, cv, review, ats_version=ats_version
    )
    projects = validate_materials_policy(native, preparation)
    exports = validate_exports(native, folder)
    client.private(scope["document_id"], DOC, in_folder=True)
    document = client.document(scope["document_id"])
    if document["revisionId"] != scope["revision"]:
        raise NativeRevisionChanged("Final native revision changed")
    for ext, item in files.items():
        if client.pinned_export(PinnedExport.model_validate(item)) != exports[f"cv.{ext}"]:
            raise QueueError("Pinned native export changed")
    profile = next(e.record for e in preparation.evidence if e.id == "profile")
    contact = {
        v["locator"]
        for v in profile.get("portfolio", [])
        if v["locator"].startswith(("https://", "http://"))
    }
    verify_project_links(native, exports, document, projects, required_contact_links=contact)
    report_data = report.model_dump(mode="json")
    manifest = ExportManifest(
        version=1,
        dispatch_id=did,
        application_id=scope["application_id"],
        materials_version=scope["materials_version"],
        document_id=scope["document_id"],
        document_revision=scope["revision"],
        ats_report_fingerprint=fingerprint(report_data),
        files=files,
    )
    payload = {
        "native_response": native.model_dump(mode="json"),
        "ats_report": report_data,
        "export_manifest": manifest.model_dump(mode="json"),
    }
    if client.document(scope["document_id"]).get("revisionId") != scope["revision"]:
        raise NativeRevisionChanged("Final native revision changed while sealing")
    if authorised_capture(settings, rid, did, scope["revision"]) != scope:
        raise QueueError("CV scope changed while sealing")
    frozen = root / "sealed-cv-response.json"
    if frozen.exists():
        response = read_json(frozen)
        if response["request_id"] != rid or response["payload"] != payload:
            raise QueueError("Existing sealed CV response differs")
    else:
        body = {
            "version": 1,
            "request_id": rid,
            "request_fingerprint": request.request_fingerprint,
            "kind": "preparation",
            "published_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "status": "completed",
            "payload": payload,
            "error_code": None,
        }
        response = body | {"response_id": fingerprint(body)}
        OrchestrationResponse.model_validate(response)
        safe_write(frozen, response)
    OrchestrationResponse.model_validate(response)
    if authorised_capture(settings, rid, did, scope["revision"]) != scope:
        raise QueueError("CV scope changed while sealing")
    return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--dispatch", required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--review", type=Path, required=True)
    args = parser.parse_args()
    if not all(ID.fullmatch(v) for v in (args.request, args.dispatch, args.nonce)):
        parser.error("Exact request, dispatch and nonce required")
    s = Settings()
    with runner_lock(s.orchestration_directory / "worker-cv-finish"):
        with connect_bridge(s) as client:
            response = seal_completed(
                s, client, args.request, args.dispatch, args.nonce, read_json(args.review)
            )
            result = publish(s, client, args.request, args.dispatch, args.nonce, response)
            print(json.dumps(result))


if __name__ == "__main__":
    main()
