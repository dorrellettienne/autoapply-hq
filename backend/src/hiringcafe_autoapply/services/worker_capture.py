"""Capture an AI-tailored native CV during its existing, verified worker lease.

Never edits CV content, changes approvals, or registers materials. The hosted
worker must still perform ATS checks and seal the response using these bytes.
"""

import argparse
import hashlib
import json
from contextlib import ExitStack, closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..config import Settings
from ..integrations.google_bridge import DOC, DRIVE, EXPORT_SLOT_SEED, MIMES, connect_bridge
from ..models.orchestration import OrchestrationRequest, PinnedExport
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_queue import STOP, SUBMISSION, ApplicationQueue
from .bridge import check_claim, export_slot_key, policy_for
from .hq import protected
from .native_cv import get_native
from .orchestration import read_json, request_status, runner_lock, safe_write


def authorised_capture(settings, request_id, dispatch_id, revision):
    """Fresh read-only check, including bound copy and current policy."""
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(closing(read_only(settings.application_database_path)))
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidates = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        row = repo.db.execute(
            "SELECT payload FROM orchestration_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if not row:
            raise QueueError("Unknown capture request")
        request = OrchestrationRequest.model_validate_json(row[0])
        if (
            request.kind != "preparation"
            or request_status(repo, request_id) != "pending"
            or request.payload.get("export_capture")
            or request.payload.get("export_recovery")
            or "typed_recovery" in request.payload
        ):
            raise QueueError("Capture requires a pending ordinary preparation request")
        row = repo.db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        if not row or row[1] != "published":
            raise QueueError("Capture requires a published processing lease")
        dispatch = json.loads(row[0])
        if (
            dispatch["id"] != dispatch_id
            or dispatch["worker"] != "hosted-chatgpt"
            or dispatch.get("version") != 2
            or not dispatch.get("claim_nonce")
        ):
            raise QueueError("Capture does not match the current hosted worker lease")
        check_claim(repo, dispatch, SimpleNamespace(request_id=request_id))
        app = repo.get(request.application_id)
        view = queue.view(app)
        job = view["vacancy"]
        expected = request.payload["expected_version"]
        if (
            job is None
            or protected(job.employer)
            or app.state in STOP | SUBMISSION
            or (app.materials_version or 0) != expected
            or app.approved_version is not None
        ):
            raise QueueError("Application is not eligible for private export")
        # The shared private-preparation policy permits an unverified employer
        # form. Reuse it through capture, sealing and publication; approval keeps
        # its separate employer verification gate.
        if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
            raise QueueError("Preparation policy changed")
        native = get_native(repo, app.id, expected + 1)
        copy = native.get("copy")
        if (
            not copy
            or copy["document_id"] == settings.google_cv_document_id
            or native["source_request_id"] != request.payload["preparation"]["request_id"]
            or revision == native["master_revision"]
        ):
            raise QueueError("Bound edited CV could not be verified")
        slots = {}
        for ext in MIMES:
            saved = repo.db.execute(
                "SELECT file_id FROM bridge_operations WHERE operation_key=?",
                (export_slot_key(dispatch_id, ext),),
            ).fetchone()
            if not saved or not saved[0]:
                raise QueueError("Reserved export slot not found")
            slots[ext] = saved[0]
        if len(set(slots.values())) != len(MIMES) or copy["document_id"] in slots.values():
            raise QueueError("Export slots do not identify distinct private binary files")
        return {
            "application_id": app.id,
            "materials_version": expected + 1,
            "document_id": copy["document_id"],
            "revision": revision,
            "slots": slots,
            "dispatch": dispatch,
        }


def freeze(folder, client, scope):
    """Keep the first captured bytes stable across retries."""
    if not folder.exists():
        blobs = client.capture_native_exports(scope["document_id"], scope["revision"])
        if set(blobs) != set(MIMES) or not all(
            0 < len(b) <= 10 * 1024 * 1024 for b in blobs.values()
        ):
            raise QueueError("Capture was empty, incomplete or oversized")
        folder.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder.parent) as tmp:
            stage = Path(tmp) / "capture"
            stage.mkdir()
            for ext, body in blobs.items():
                (stage / f"cv.{ext}").write_bytes(body)
            metadata = {
                "document_id": scope["document_id"],
                "revision": scope["revision"],
                "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()},
            }
            (stage / "capture.json").write_text(json.dumps(metadata), encoding="utf-8")
            stage.rename(folder)
    meta = json.loads((folder / "capture.json").read_text(encoding="utf-8"))
    blobs = {ext: (folder / f"cv.{ext}").read_bytes() for ext in MIMES}
    if meta != {
        "document_id": scope["document_id"],
        "revision": scope["revision"],
        "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()},
    }:
        raise QueueError("Local capture conflicts with the requested native revision")
    return blobs


def upload_exact(client, identifier, mime, content, guard, *, previous_pin=None):
    """Replace the seed or the verified previous capture; reject other writes."""
    if identifier in client.forbidden:
        raise QueueError("Protected file cannot be an export slot")
    client.private(identifier, mime, in_folder=True)
    url = f"{DRIVE}/{identifier}"
    head = client.call("GET", url, params={"fields": "headRevisionId"})["headRevisionId"]
    previous = client.call("GET", url, params={"alt": "media"}, binary=True)
    if previous != content:
        if previous_pin is None:
            authorized_previous = previous == EXPORT_SLOT_SEED
        else:
            authorized_previous = (
                previous_pin.file_id == identifier
                and previous_pin.mime_type == mime
                and previous_pin.revision_id == head
                and client.pinned_export(previous_pin) == previous
            )
        if not authorized_previous:
            raise QueueError("Reserved export already contains conflicting bytes")
        guard()
        client.private(identifier, mime, in_folder=True)
        if client.call("GET", url, params={"fields": "headRevisionId"})["headRevisionId"] != head:
            raise QueueError("Reserved export changed before replacement")
        # Only the single active worker may invoke this helper. No second writer.
        client.call(
            "PATCH",
            f"https://www.googleapis.com/upload/drive/v3/files/{identifier}",
            params={"uploadType": "media", "fields": "id,headRevisionId"},
            headers={"Content-Type": mime},
            data=content,
        )
    guard()
    client.private(identifier, mime, in_folder=True)
    revision = client.call("GET", url, params={"fields": "headRevisionId"})["headRevisionId"]
    item = PinnedExport(
        file_id=identifier,
        revision_id=revision,
        mime_type=mime,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    if client.pinned_export(item) != content:
        raise QueueError("Pinned export differs from locally captured bytes")
    return item.model_dump(mode="json")


class NativeRevisionChanged(QueueError):
    """The bound native document no longer has the captured revision."""


def capture(settings, client, request_id, dispatch_id, revision, *, recheck=False):
    root = settings.orchestration_directory / "worker-captures" / dispatch_id

    def guard():
        if authorised_capture(settings, request_id, dispatch_id, revision) != scope:
            raise QueueError("Capture scope changed")
        client.private(scope["document_id"], DOC, in_folder=True)
        if client.document(scope["document_id"]).get("revisionId") != revision:
            raise NativeRevisionChanged("Native CV revision changed")

    with runner_lock(root):
        client.check()
        previous = {}
        destination = root
        if recheck:
            if (root / "sealed-cv-response.json").exists():
                raise QueueError("A sealed response cannot be recaptured")
            before = read_json(root / "receipt.json")
            old_scope = authorised_capture(
                settings, request_id, dispatch_id, before["document_revision"]
            )
            previous = {
                ext: PinnedExport.model_validate(item) for ext, item in before["files"].items()
            }
            if (
                before["dispatch_id"] != dispatch_id
                or before["document_id"] != old_scope["document_id"]
                or before["materials_version"] != old_scope["materials_version"]
                or before["application_id"] != old_scope["application_id"]
                or {ext: item.file_id for ext, item in previous.items()} != old_scope["slots"]
            ):
                raise QueueError("Previous capture scope differs")
            destination = root / "revision-recheck"
            attempt = destination / "revision.json"
            client.private(old_scope["document_id"], DOC, in_folder=True)
            live = client.document(old_scope["document_id"]).get("revisionId")
            if not live or live == before["document_revision"]:
                raise QueueError("A different live native revision is required")
            if attempt.exists():
                if read_json(attempt) != {"revision": live}:
                    raise NativeRevisionChanged("Native CV changed again during recapture")
            else:
                safe_write(attempt, {"revision": live})
            revision = live
        scope = authorised_capture(settings, request_id, dispatch_id, revision)
        guard()
        blobs = freeze(destination / "bytes", client, scope)
        files = {}
        for ext, mime in MIMES.items():
            guard()
            files[ext] = upload_exact(
                client, scope["slots"][ext], mime, blobs[ext], guard,
                previous_pin=previous.get(ext),
            )
        guard()
        result = {
            "status": "exports_captured_not_ats_verified",
            "dispatch_id": dispatch_id,
            "application_id": scope["application_id"],
            "materials_version": scope["materials_version"],
            "document_id": scope["document_id"],
            "document_revision": revision,
            "files": files,
        }
        receipt = destination / "receipt.json"
        if receipt.exists() and read_json(receipt) != result:
            raise QueueError("Existing capture receipt differs from current export revisions")
        if not receipt.exists():
            safe_write(receipt, result)
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--dispatch", required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    settings = Settings()
    with connect_bridge(settings) as client:
        result = capture(settings, client, args.request, args.dispatch, args.revision)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
