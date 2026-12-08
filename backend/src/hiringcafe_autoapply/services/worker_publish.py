"""Publish one exact sealed ordinary worker response under its verified lease."""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..integrations.google_bridge import DOC, DOCS, connect_bridge
from ..models.application import fingerprint
from ..models.materials import ATSReport
from ..models.native_cv import NativeHostedResponse
from ..models.orchestration import (
    OrchestrationResponse,
    PreparationEnvelope,
    ScreeningResponse,
    SuitabilityResponse,
)
from ..storage.application_repository import QueueError
from .bridge import RESPONSE_COLUMNS, RESPONSE_TAB, read_hosted_response, retrieve_exports
from .master_cv import read_paragraphs
from .native_cv import validate_exports
from .orchestration import read_json, runner_lock, vacancy_payload
from .screening_evidence import validate_screening_context, validate_screening_result
from .worker_capture import authorised_capture
from .worker_claim import doc_url, latest, open_queue, reserved_file, signal_bridge, verify_grant


def metadata(wrapper, slot):
    response = OrchestrationResponse.model_validate(wrapper["response"])
    dispatch = wrapper["dispatch"]
    return [
        1,
        response.response_id,
        response.request_id,
        response.request_fingerprint,
        response.kind,
        wrapper["response"]["published_at"],
        doc_url(slot),
        fingerprint(wrapper),
        response.status,
        response.error_code or "",
        dispatch["id"],
        dispatch["worker"],
        dispatch["fence"],
    ]


def response_row(rows, dispatch_id, expected):
    matches = [
        (i, row) for i, row in enumerate(rows, 1) if len(row) > 10 and row[10] == dispatch_id
    ]
    if not matches:
        return None
    if len(matches) != 1 or matches[0][1] != expected:
        raise QueueError("Existing bridge row conflicts with this response")
    return matches[0][0]


def check_completed_payload(queue, settings, client, request, dispatch, response):
    if response.status != "completed":
        return
    if request.kind == "screening":
        context = validate_screening_context(queue, settings, request)
        validate_screening_result(context, ScreeningResponse.model_validate(response.payload))
    elif request.kind == "suitability":
        result = SuitabilityResponse.model_validate(response.payload)
        job = queue.view(queue.repo.get(request.application_id))["vacancy"]
        if (
            not job
            or result.vacancy_fingerprint != request.payload.get("vacancy_fingerprint")
            or result.vacancy_fingerprint != fingerprint(vacancy_payload(job))
        ):
            raise QueueError("Suitability response refers to a stale vacancy")
    elif request.kind == "preparation":
        if request.payload.get("export_capture") or request.payload.get("export_recovery"):
            raise QueueError("Use the existing recovery contract")
        prepared = PreparationEnvelope.model_validate(response.payload)
        native = NativeHostedResponse.model_validate(prepared.native_response)
        ats = ATSReport.model_validate(prepared.ats_report)
        manifest = prepared.export_manifest
        if manifest is None:
            raise QueueError("Pinned manifest required")
        doc = native.native_document
        scope = authorised_capture(
            settings, request.request_id, dispatch["id"], doc.edited_revision
        )
        if (
            manifest.document_id != scope["document_id"]
            or manifest.materials_version != scope["materials_version"]
            or doc.copy_identity.document_id != scope["document_id"]
            or ats.final.source_text_fingerprint != fingerprint(native.cv_content)
            or ats.final.assessed_text_fingerprint != fingerprint(native.cv_content)
            or doc.final_ats_fingerprint != fingerprint(ats.final.model_dump(mode="json"))
            or native.source_request_id != request.payload["preparation"]["request_id"]
            or ats.source_request_id != native.source_request_id
        ):
            raise QueueError("Preparation envelope does not match the authorised capture")
        preparation = queue.load_request(request.application_id, native.source_request_id)
        native.validate_against(preparation)
        from .cv_policy import validate_materials_policy
        from .orchestration import bind_bridge_ats_digest

        validate_materials_policy(native, preparation)
        bind_bridge_ats_digest(ats, native, verified_manifest=True)
        if ats.job_description_fingerprint != fingerprint(preparation.vacancy.description):
            raise QueueError("ATS report refers to a changed description")
        if ats.version >= 2:
            from .ats_baseline import original_text
            from .hybrid_ats import validate_hybrid

            baseline = original_text(settings, ats.version, doc.source_fingerprint, client=client)
            validate_hybrid(ats, preparation, native.cv_content, baseline)
        blobs = retrieve_exports(
            queue.repo, client, manifest, prepared.ats_report, dispatch, request, doc
        )
        folder = settings.orchestration_directory / "worker-captures" / dispatch["id"] / "bytes"
        if validate_exports(native, folder) != {f"cv.{ext}": b for ext, b in blobs.items()}:
            raise QueueError("Pinned exports differ from the verified local capture")
    else:
        raise QueueError("Unsupported ordinary worker response")


def write_claim_slot(client, slot, expected_claim, wrapper, guard):
    document = client.document(slot)
    current = "\n".join(row["text"] for row in read_paragraphs(document))
    body = json.loads(current)
    if body == wrapper:
        return
    if body != expected_claim:
        raise QueueError("Response document differs from exact claim or sealed response")
    tabs = document.get("tabs", [])
    if len(tabs) != 1 or tabs[0].get("childTabs") or not document.get("revisionId"):
        raise QueueError("Unexpected response document layout")
    guard()
    client.call(
        "POST",
        f"{DOCS}/{slot}:batchUpdate",
        json={
            "writeControl": {"requiredRevisionId": document["revisionId"]},
            "requests": [
                {
                    "replaceAllText": {
                        "containsText": {"text": current, "matchCase": True},
                        "replaceText": json.dumps(
                            wrapper, ensure_ascii=False, separators=(",", ":")
                        ),
                        "tabsCriteria": {"tabIds": [tabs[0]["tabProperties"]["tabId"]]},
                    }
                }
            ],
        },
    )
    if json.loads(client.text(slot)) != wrapper:
        raise QueueError("Response document readback failed")


def publish(settings, client, request_id, dispatch_id, nonce, raw_response):
    response = OrchestrationResponse.model_validate(raw_response)
    if response.request_id != request_id:
        raise QueueError("Response belongs to a different request")
    with runner_lock(settings.orchestration_directory / "worker-response-publish"):
        client.check()
        client.check_header(RESPONSE_TAB, RESPONSE_COLUMNS)
        grant = verify_grant(settings, client, request_id, dispatch_id, nonce)
        if not grant or grant["status"] != "lease_verified":
            raise QueueError("Verified processing lease is required")
        dispatch = grant["dispatch"]
        wrapper = {"dispatch": dispatch, "response": raw_response}
        with open_queue(settings) as queue:
            request, actual, status = latest(queue, request_id)
            if (
                actual != dispatch
                or status != "published"
                or request.kind != response.kind
                or request.request_fingerprint != response.request_fingerprint
                or not request.created_at <= response.published_at <= datetime.now(UTC)
                or response.published_at >= datetime.fromisoformat(dispatch["lease_expires_at"])
                or "typed_recovery" in request.payload
            ):
                raise QueueError("Response does not match the current ordinary request")
            slot = reserved_file(queue.repo, fingerprint(["response-slot", dispatch_id]))
            if slot in client.forbidden:
                raise QueueError("Protected response destination")
            client.private(slot, DOC, in_folder=True)
            cells = metadata(wrapper, slot)
            check_completed_payload(queue, settings, client, request, dispatch, response)

        def guard():
            current = verify_grant(settings, client, request_id, dispatch_id, nonce)
            if not current or current["dispatch"] != dispatch:
                raise QueueError("Lease changed before publication")
            client.private(slot, DOC, in_folder=True)
            if request.kind == "preparation" and response.status == "completed":
                document = response.payload["export_manifest"]
                if (
                    client.document(document["document_id"]).get("revisionId")
                    != document["document_revision"]
                ):
                    raise QueueError("Native revision changed before publication")

        rows = client.values(RESPONSE_TAB, "A1:M")
        existing = response_row(rows, dispatch_id, cells)
        if existing is not None:
            with open_queue(settings) as queue:
                if read_hosted_response(queue, client, cells) != wrapper:
                    raise QueueError("Existing bridge response differs")
            return {
                "status": "response_replayed",
                "row": existing,
                "response_id": response.response_id,
            }
        original = dispatch | {"claim_nonce": None, "lease_expires_at": dispatch["expires_at"]}
        expected = {"dispatch": original, "claim_nonce": nonce}
        guard()
        write_claim_slot(client, slot, expected, wrapper, guard)
        guard()
        rows = client.values(RESPONSE_TAB, "A1:M")
        existing = response_row(rows, dispatch_id, cells)
        row = existing if existing is not None else len(rows) + 1
        if existing is None:
            client.put_row(RESPONSE_TAB, row, cells)
        with open_queue(settings) as queue:
            if read_hosted_response(queue, client, cells) != wrapper:
                raise QueueError("Published private response could not be verified")
        if response.kind in {"preparation", "screening"}:
            signal_bridge(settings, request_id, dispatch_id, "response")
        return {
            "status": "private_response_published_and_read_back",
            "row": row,
            "response_id": response.response_id,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--dispatch", required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    if not all(re.fullmatch("[a-f0-9]{64}", v) for v in (args.request, args.dispatch, args.nonce)):
        parser.error("Exact request, dispatch and claim nonce required")
    settings = Settings()
    with connect_bridge(settings) as client:
        result = publish(
            settings, client, args.request, args.dispatch, args.nonce, read_json(args.input)
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
