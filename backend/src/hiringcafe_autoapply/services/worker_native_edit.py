"""Apply an AI-authored, tightly scoped CV edit plan to its leased native copy."""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..integrations.google_bridge import DOC, DOCS, connect_bridge
from ..integrations.google_docs import read_master_cv
from ..models.application import PreparationRequest
from ..storage.application_repository import QueueError
from .bridge import policy_for
from .cv_policy import (
    GITHUB_PROJECT_URL,
    INTERNAL_LEARNING,
    repository_links,
    verify_public_repository,
)
from .master_cv import master_source, read_paragraphs
from .native_cv import get_native
from .orchestration import read_json, runner_lock
from .worker_claim import latest, open_queue, verify_grant

# This is the currently approved master layout, not a general document editor.
# A changed layout must be reviewed rather than silently guessing editable ranges.
EDITABLE = {1, 4, 7, 8, 9, 10, 11, 18, 19, 20, 25, 26, 27}
PROJECT = 17
HEADINGS = {
    3: "professional overview",
    5: "work experience",
    16: "technical projects",
    21: "education & certifications",
    24: "skills",
}
ID = re.compile(r"[a-f0-9]{64}")


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


def norm(text):
    return " ".join(text.casefold().split())


def content(rows):
    return [(r["text"], r["bullet"], r["links"]) for r in rows]


def layout(rows):
    if (
        len(rows) != 28
        or any(norm(rows[i]["text"]) != value for i, value in HEADINGS.items())
        or not norm(rows[6]["text"]).startswith("central administration & admissions assistant")
        or not norm(rows[12]["text"]).startswith("earlier customer facing experience")
        or not rows[PROJECT]["text"].startswith("Booking Engine |")
        or any(not rows[i]["bullet"] for i in (7, 8, 9, 10, 11, 18, 19, 20))
        or any(rows[i]["links"] for i in EDITABLE)
    ):
        raise QueueError("Unrecognised master CV layout; review instead of editing")
    if len(rows[PROJECT]["links"]) != 1:
        raise QueueError("Expected one existing Booking Engine repository link")
    return rows[PROJECT]["links"][0]["locator"]


def proposed(rows, draft, evidence_ids):
    repo = layout(rows)
    if (
        not isinstance(draft, dict)
        or set(draft) != {"copy_revision", "edits"}
        or not isinstance(draft["copy_revision"], str)
        or not isinstance(draft["edits"], list)
        or not 2 <= len(draft["edits"]) <= len(EDITABLE)
    ):
        raise QueueError("Expected copy revision and bounded AI edit list")
    edits = {}
    for item in draft["edits"]:
        if not isinstance(item, dict) or set(item) != {"index", "text", "evidence_ids"}:
            raise QueueError("Expected exact edit fields")
        index, value, evidence = item["index"], item["text"], item["evidence_ids"]
        if (
            type(index) is not int
            or index not in EDITABLE
            or index in edits
            or not isinstance(value, str)
            or not value
            or value != value.strip()
            or len(value) > 1200
            or "\r" in value
            or "\n" in value
            or value.count("\t") != rows[index]["text"].count("\t")
            or INTERNAL_LEARNING.search(value)
            or GITHUB_PROJECT_URL.search(value)
            or not isinstance(evidence, list)
            or not evidence
            or not all(isinstance(x, str) and x in evidence_ids for x in evidence)
            or len(set(evidence)) != len(evidence)
        ):
            raise QueueError("Edit scope, evidence, text or template structure differs")
        if value != rows[index]["text"]:
            edits[index] = value
    if not {1, 4} <= edits.keys():
        raise QueueError("Require an individually tailored headline and overview")
    edits[PROJECT] = "Booking Engine | Python and Git project | GitHub Project Link: Link"
    original = [r["text"] for r in rows]
    for i, new in edits.items():
        old = original[i]
        if sum(t.count(old) for t in original) != 1:
            raise QueueError("Original paragraph is not a unique exact replacement")
        if any(original[j] in new for j in edits if j != i):
            raise QueueError("Overlapping replacement plan")
    expected = [edits.get(i, text) for i, text in enumerate(original)]
    return edits, expected, repo


def batch_requests(document, rows, edits, repo):
    tabs = document.get("tabs", [])
    if len(tabs) != 1 or tabs[0].get("childTabs"):
        raise QueueError("Expected one flat native CV tab")
    tab_id = tabs[0]["tabProperties"]["tabId"]
    nodes = tabs[0]["documentTab"]["body"]["content"]
    if any("table" in node or "tableOfContents" in node for node in nodes):
        raise QueueError("Unsupported native layout")
    paragraphs = []
    for node in nodes:
        raw = "".join(
            e["textRun"].get("content", "")
            for e in node.get("paragraph", {}).get("elements", [])
            if "textRun" in e
        )
        if raw.strip():
            paragraphs.append((node["startIndex"], raw))
    if len(paragraphs) != len(rows) or any(
        raw.strip() != r["text"] for (_, raw), r in zip(paragraphs, rows, strict=True)
    ):
        raise QueueError("Raw paragraph positions differ")
    requests = [
        {
            "replaceAllText": {
                "containsText": {"text": rows[i]["text"], "matchCase": True},
                "replaceText": text,
                "tabsCriteria": {"tabIds": [tab_id]},
            }
        }
        for i, text in sorted(edits.items())
    ]
    start, raw = paragraphs[PROJECT]
    start += utf16(raw[: len(raw) - len(raw.lstrip())])
    start += sum(utf16(new) - utf16(rows[i]["text"]) for i, new in edits.items() if i < PROJECT)
    end = start + utf16(edits[PROJECT])
    requests.extend(
        [
            {
                "updateTextStyle": {
                    "range": {"startIndex": start, "endIndex": end, "tabId": tab_id},
                    "textStyle": {},
                    "fields": "link",
                }
            },
            {
                "updateTextStyle": {
                    "range": {"startIndex": end - 4, "endIndex": end, "tabId": tab_id},
                    "textStyle": {"link": {"url": repo}},
                    "fields": "link",
                }
            },
        ]
    )
    return requests


def assert_readback(before, after, expected, repo):
    if len(before) != len(after):
        raise QueueError("Edited native CV changed paragraph structure")
    for i, (old, new) in enumerate(zip(before, after, strict=True)):
        links = [{"label": "Link", "locator": repo}] if i == PROJECT else old["links"]
        if new["text"] != expected[i] or new["bullet"] != old["bullet"] or new["links"] != links:
            raise QueueError("Native CV readback differs from scoped edit plan")


def apply(settings, client, request_id, dispatch_id, nonce, draft):
    with runner_lock(settings.orchestration_directory / "worker-native-edit"):
        grant = verify_grant(settings, client, request_id, dispatch_id, nonce)
        if not grant or grant["status"] != "lease_verified":
            raise QueueError("Verified CV processing lease required")
        with open_queue(settings) as queue:
            request, dispatch, status = latest(queue, request_id)
            if (
                request.kind != "preparation"
                or status != "published"
                or dispatch != grant["dispatch"]
                or request.payload.get("export_capture")
                or request.payload.get("export_recovery")
                or "typed_recovery" in request.payload
            ):
                raise QueueError("Expected ordinary leased CV preparation")
            if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
                raise QueueError("CV preparation policy changed")
            preparation = PreparationRequest.model_validate(request.payload["preparation"])
            if preparation.requested_materials != ["cv"] or preparation.questions:
                raise QueueError("Only CV-only requests can use the local editor")
            native = get_native(
                queue.repo, request.application_id, request.payload["expected_version"] + 1
            )
        master = read_master_cv(settings)
        if master_source(master)["fingerprint"] != native["source_fingerprint"]:
            raise QueueError("Protected master changed")
        identifier = native["copy"]["document_id"]
        if identifier in client.forbidden:
            raise QueueError("Native CV copy is protected")
        client.private(identifier, DOC, in_folder=True)
        doc = client.document(identifier)
        rows = read_paragraphs(doc)
        if (
            doc.get("revisionId") != draft.get("copy_revision")
            or doc.get("documentId") != identifier
            or content(rows) != content(read_paragraphs(master))
        ):
            raise QueueError("Native copy changed; use reviewed recovery")
        edits, expected, repo = proposed(rows, draft, {e.id for e in preparation.evidence})
        projects = repository_links(preparation, expected[PROJECT])
        if repo.casefold() not in projects.get("Booking Engine", set()):
            raise QueueError("Repository link is not supported by authorised evidence")
        verify_public_repository(repo)
        requests = batch_requests(doc, rows, edits, repo)
        # Guard immediately before the only write. The provider enforces revision control.
        current = verify_grant(settings, client, request_id, dispatch_id, nonce)
        if not current or current["dispatch"] != dispatch:
            raise QueueError("Lease changed before edit")
        client.private(identifier, DOC, in_folder=True)
        result = client.call(
            "POST",
            f"{DOCS}/{identifier}:batchUpdate",
            json={
                "writeControl": {"requiredRevisionId": doc["revisionId"]},
                "requests": requests,
            },
        )
        replies = result.get("replies", [])
        if len(replies) != len(requests) or any(
            r.get("replaceAllText", {}).get("occurrencesChanged") != 1
            for r in replies[: len(edits)]
        ):
            raise QueueError("Native edit occurrence counts differ; private review required")
        final = client.document(identifier)
        if not final.get("revisionId") or final["revisionId"] == doc["revisionId"]:
            raise QueueError("Edited native revision unavailable")
        assert_readback(rows, read_paragraphs(final), expected, repo)
        return {
            "status": "native_cv_edit_verified",
            "document_id": identifier,
            "revision": final["revisionId"],
            "edited_paragraphs": len(edits),
            "checked_at": datetime.now(UTC).isoformat(),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--dispatch", required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    if not all(ID.fullmatch(v) for v in (args.request, args.dispatch, args.nonce)):
        parser.error("Exact request, dispatch and nonce required")
    s = Settings()
    draft = read_json(args.plan)
    with connect_bridge(s) as client:
        print(json.dumps(apply(s, client, args.request, args.dispatch, args.nonce, draft)))


if __name__ == "__main__":
    main()
