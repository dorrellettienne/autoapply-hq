"""Executable capability preflight for ordinary CV-only preparation.

No candidate material edits or claims. The synthetic native fixture is private
and reusable; this probe does not establish hosted ATS availability.
"""

import argparse
import json
from datetime import UTC, datetime
from io import BytesIO

from ..config import Settings
from ..integrations.google_bridge import DOC, DOCS, MIMES, connect_bridge
from ..integrations.google_docs import read_master_cv
from ..models.application import PreparationRequest, fingerprint
from ..storage.application_repository import QueueError
from .ats_baseline import native_master_text
from .bridge import policy_for
from .evidence_coverage import bullet_coverage
from .master_cv import master_source, read_paragraphs
from .native_cv import get_native, tokens
from .orchestration import runner_lock, safe_write
from .worker_claim import check_offer, latest, open_queue

FIXTURE_NAME = "AutoApply Synthetic Native CV Capability Test"
FIXTURE_KEY = fingerprint(["synthetic-native-cv-capability", 1])
BEFORE = "Synthetic capability test: initial native text."
AFTER = "Synthetic capability test: revision guarded native text."


def verify_fixture(client):
    """Exercise the same existing file-scoped Docs and export APIs as production."""
    from docx import Document
    from pypdf import PdfReader

    client.check()
    identifier = client.find_operation(FIXTURE_KEY)
    if not identifier:
        identifier = client.create_document(FIXTURE_KEY, FIXTURE_NAME)
    if identifier in client.forbidden:
        raise QueueError("Synthetic fixture identifies a protected file")

    def read():
        if client.private(identifier, DOC, in_folder=True).get("name") != FIXTURE_NAME:
            raise QueueError("Synthetic fixture identity changed")
        doc = client.document(identifier)
        if doc.get("documentId") != identifier or not doc.get("revisionId"):
            raise QueueError("Synthetic fixture revision missing")
        return doc, "\n".join(x["text"] for x in read_paragraphs(doc))

    doc, text = read()
    if text not in {"", BEFORE, AFTER}:
        raise QueueError("Unexpected synthetic fixture content")
    # Reset only this synthetic document to its exact fixture state.
    if text != BEFORE:
        request = (
            {
                "replaceAllText": {
                    "containsText": {"text": AFTER, "matchCase": True},
                    "replaceText": BEFORE,
                }
            }
            if text == AFTER
            else {"insertText": {"location": {"index": 1}, "text": BEFORE}}
        )
        client.call(
            "POST",
            f"{DOCS}/{identifier}:batchUpdate",
            json={"writeControl": {"requiredRevisionId": doc["revisionId"]}, "requests": [request]},
        )
    doc, text = read()
    if text != BEFORE:
        raise QueueError("Synthetic fixture initial readback failed")
    revision = doc["revisionId"]
    client.call(
        "POST",
        f"{DOCS}/{identifier}:batchUpdate",
        json={
            "writeControl": {"requiredRevisionId": revision},
            "requests": [
                {
                    "replaceAllText": {
                        "containsText": {"text": BEFORE, "matchCase": True},
                        "replaceText": AFTER,
                    }
                }
            ],
        },
    )
    final, text = read()
    if text != AFTER or final["revisionId"] == revision:
        raise QueueError("Synthetic revision guarded edit not verified")
    exports = client.capture_native_exports(identifier, final["revisionId"])
    if set(exports) != set(MIMES) or not all(exports.values()):
        raise QueueError("Synthetic fixture export incomplete")
    word = "\n".join(p.text for p in Document(BytesIO(exports["docx"])).paragraphs)
    pages = PdfReader(BytesIO(exports["pdf"])).pages
    pdf = "\n".join(p.extract_text() or "" for p in pages)
    txt = exports["txt"].decode("utf-8-sig")
    if len(pages) != 1 or any(tokens(x) != tokens(AFTER) for x in (word, pdf, txt)):
        raise QueueError("Synthetic native export content differs")
    return {
        "status": "native_edit_export_verified",
        "fixture_document_id": identifier,
        "exports": {ext: len(data) for ext, data in exports.items()},
        "pages": 1,
    }


def context(settings, client, request_id=None, dispatch_id=None, *, durable_cv=False):
    offer = check_offer(settings, client, request_id, dispatch_id, durable_cv=durable_cv)
    if offer["kind"] != "preparation":
        raise QueueError("Highest-priority offer is not CV preparation")
    with open_queue(settings) as queue:
        request, dispatch, status = latest(queue, offer["request_id"])
        if status != "published" or dispatch["id"] != offer["dispatch_id"]:
            raise QueueError("Preparation offer changed")
        preparation = PreparationRequest.model_validate(request.payload["preparation"])
        if (
            preparation.requested_materials != ["cv"]
            or preparation.questions
            or request.payload.get("export_capture")
            or request.payload.get("export_recovery")
            or "typed_recovery" in request.payload
        ):
            raise QueueError("Expected ordinary CV-only preparation")
        policy_id, _ = policy_for(queue, settings, request)
        if policy_id != dispatch["policy_id"]:
            raise QueueError("Preparation policy changed")
        native = get_native(
            queue.repo, request.application_id, request.payload["expected_version"] + 1
        )
    master = read_master_cv(settings)
    if master_source(master)["fingerprint"] != native["source_fingerprint"]:
        raise QueueError("Protected master source changed")
    copy_id = native["copy"]["document_id"]
    if copy_id in client.forbidden:
        raise QueueError("Bound copy is protected")
    client.private(copy_id, DOC, in_folder=True)
    copy = client.document(copy_id)
    master_rows, copy_rows = read_paragraphs(master), read_paragraphs(copy)

    def content(rows):
        return [(r["text"], r["bullet"], r["links"]) for r in rows]

    if not copy.get("revisionId") or copy.get("documentId") != copy_id:
        raise QueueError("Bound native copy revision unavailable")
    if content(master_rows) != content(copy_rows):
        raise QueueError("Bound CV differs from master; requires existing recovery workflow")
    return {
        "status": "cv_preflight_verified",
        "offer": offer,
        "policy_id": policy_id,
        "copy_id": copy_id,
        "copy_revision": copy["revisionId"],
        "master_fingerprint": native["source_fingerprint"],
        "ats_version": 3,
        "original_text": native_master_text(settings, client, master, native["source_fingerprint"]),
        "master_rows": master_rows,
        "evidence_coverage": bullet_coverage(
            master, preparation.model_dump(mode="json")["evidence"]
        ),
        "copy_rows": copy_rows,
        "preparation": preparation.model_dump(mode="json"),
        "native_plan": native,
        "ats_required": "genuine structural ATS action on original and final; not yet verified",
        "writing_style_required": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", action="store_true")
    mode.add_argument("--context", action="store_true")
    args = parser.parse_args()
    s = Settings()
    with connect_bridge(s) as client:
        if args.fixture:
            with runner_lock(s.orchestration_directory / "cv-capability-fixture"):
                result = verify_fixture(client)
                result["checked_at"] = datetime.now(UTC).isoformat()
                safe_write(
                    s.orchestration_directory / "cv-capability-fixture" / "latest.json", result
                )
        else:
            result = context(s, client)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
