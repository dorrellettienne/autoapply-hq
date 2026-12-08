"""Versioned ATS baseline: use identical native Google TXT extraction.

Version 1/2 reports retain their original byte-for-byte verification contract.
Version 3 uses a read-only, revision-guarded TXT export of the protected master.
No native edits, new scopes or changes to the master.
"""

from ..integrations.google_bridge import DRIVE, MIMES, connect_bridge, file_id
from ..integrations.google_docs import read_master_cv
from ..storage.application_repository import QueueError
from .master_cv import master_source, read_paragraphs


def export_text(blob):
    if not isinstance(blob, bytes) or not 0 < len(blob) <= 10 * 1024 * 1024:
        raise QueueError("Native TXT export is empty or oversized")
    text = blob.decode("utf-8-sig").strip().replace("\r\n", "\n")
    if not text or "\x00" in text:
        raise QueueError("Invalid native TXT export")
    return text


def validate_bullets(text, rows):
    expected = [r["text"] for r in rows if r["bullet"]]
    actual = [line.strip()[2:] for line in text.splitlines() if line.strip().startswith("* ")]
    if not expected or actual != expected:
        raise QueueError("Native TXT bullet order or content differs from source document")


def native_master_text(settings, client, master, expected_fingerprint):
    identifier = file_id(settings.google_cv_document_id)
    if master.get("documentId") != identifier:
        raise QueueError("Protected master identity differs")
    if master_source(master)["fingerprint"] != expected_fingerprint:
        raise QueueError("Protected master source changed")
    before = client.document(identifier)
    if (
        before.get("documentId") != identifier
        or not before.get("revisionId")
        or master_source(before)["fingerprint"] != expected_fingerprint
    ):
        raise QueueError("Protected master read-only export source differs")
    text = export_text(
        client.call(
            "GET", f"{DRIVE}/{identifier}/export", params={"mimeType": MIMES["txt"]}, binary=True
        )
    )
    after = client.document(identifier)
    if (
        after.get("documentId") != identifier
        or after.get("revisionId") != before["revisionId"]
        or master_source(after)["fingerprint"] != expected_fingerprint
    ):
        raise QueueError("Protected master changed during TXT export")
    validate_bullets(text, read_paragraphs(master))
    return text


def original_text(settings, version, expected_fingerprint, *, client=None, master=None):
    master = master if master is not None else read_master_cv(settings)
    if master_source(master)["fingerprint"] != expected_fingerprint:
        raise QueueError("Protected master source changed")
    if version in {1, 2}:
        return "\n".join(row["text"] for row in read_paragraphs(master))
    if version != 3:
        raise QueueError("Unknown ATS extraction version")
    if client is not None:
        return native_master_text(settings, client, master, expected_fingerprint)
    with connect_bridge(settings) as bridge:
        return native_master_text(settings, bridge, master, expected_fingerprint)
