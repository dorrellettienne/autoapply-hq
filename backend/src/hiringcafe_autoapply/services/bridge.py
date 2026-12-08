"""Durable publication, leased hosted responses and private native preparation."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import AwareDatetime, Field

from ..integrations.google_bridge import DOC, DRIVE, MIMES
from ..models.application import Contract, Text, fingerprint
from ..models.materials import ATSReport
from ..models.native_cv import (
    CopyIdentity,
    CopyPlanInput,
    NativeHostedDraft,
    NativeHostedResponse,
    seal_native,
)
from ..models.orchestration import (
    REQUEST_HEADERS,
    REQUEST_TAB,
    RESPONSE_HEADERS,
    RESPONSE_TAB,
    OrchestrationRequest,
    OrchestrationResponse,
    PinnedExport,
    PreparationEnvelope,
)
from ..storage.application_repository import QueueError
from .master_cv import master_source
from .native_cv import begin_copy, bind_copy, plan_native, validate_exports
from .orchestration import (
    bind_bridge_ats_digest,
    import_response,
    issue_request,
    request_status,
    safe_write,
    vacancy_payload,
)

REQUEST_COLUMNS = (
    *REQUEST_HEADERS,
    "dispatch_id",
    "worker",
    "fence",
    "lease_expires_at",
    "expires_at",
)
RESPONSE_COLUMNS = (*RESPONSE_HEADERS, "dispatch_id", "worker", "fence")
CHANNELS = {REQUEST_TAB: REQUEST_COLUMNS, RESPONSE_TAB: RESPONSE_COLUMNS}
WORKER_RETRY_CODES = {"usage_limit", "worker_unavailable", "temporarily_unavailable"}
MAX_DISPATCH_ATTEMPTS = 3
QUEUED_REQUEST_HOURS = 72
ACTIVE_PROCESSING_MINUTES = 30
DURABLE_CV_PROCESSING_MINUTES = 90


class PreparationPolicy(Contract):
    expires_at: AwareDatetime
    application_ids: list[int] = Field(min_length=1)
    evidence_ids: list[Text] = Field(min_length=1)
    master_document_id: Text
    private_folder_id: Text
    approval_reference: Text


def now():
    return datetime.now(UTC)


def request_expiry(request):
    return request.created_at + timedelta(hours=48 if request.kind == "preparation" else 24)


def queued_request_expiry(request):
    return request.created_at + timedelta(hours=QUEUED_REQUEST_HOURS)


def dispatch_state(request, dispatch, status, timestamp):
    if status in {"completed", "superseded"}:
        return status
    deadline = (
        datetime.fromisoformat(dispatch["expires_at"])
        if dispatch and "expires_at" in dispatch
        else request_expiry(request)
    )
    if timestamp >= deadline:
        return "expired"
    if status == "review_required":
        return status
    if dispatch is None:
        return "queued"
    if dispatch.get("version") == 2 and dispatch["claim_nonce"] is None:
        return "awaiting_claim" if status == "published" else "queued"
    lease = datetime.fromisoformat(dispatch["lease_expires_at"])
    if timestamp < lease:
        return {
            "reserved": "queued",
            "retry_wait": "backoff",
        }.get(status, "awaiting_worker")
    if request.kind == "preparation":
        return "review_required"
    if dispatch["fence"] >= MAX_DISPATCH_ATTEMPTS:
        return "retry_exhausted"
    if timestamp < lease + timedelta(minutes=5 * 2 ** (dispatch["fence"] - 1)):
        return "backoff"
    return "queued"


def set_policy(repo, policy):
    if policy and policy.expires_at <= now():
        raise QueueError("Preparation policy is expired")
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE bridge_policies SET active=0 WHERE active=1")
        if policy:
            return db.execute(
                "INSERT INTO bridge_policies VALUES (NULL,?,1)", (policy.model_dump_json(),)
            ).lastrowid
    return None


def interest_ids(repo, row, *, eligible_ids=None):
    """Explicit per-vacancy grants bound to the unchanged base policy and identity."""
    if not row:
        return set()
    policy_id, raw = row
    base = PreparationPolicy.model_validate_json(raw)
    digest = fingerprint(base.model_dump(mode="json"))
    result = set()
    query = (
        "SELECT application_id,detail FROM application_events "
        "WHERE action='private_preparation_interest'"
    )
    if eligible_ids is None:
        events = repo.db.execute(query + " ORDER BY id")
    else:
        events = repo.db.execute(
            query + " AND application_id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (json.dumps(list(eligible_ids)),),
        )
    for app_id, detail in events:
        grant = json.loads(detail)
        if grant.get("policy_id") != policy_id or grant.get("policy_fingerprint") != digest:
            continue
        app = repo.get(app_id)
        if grant.get("hiringcafe_id") == app.hiringcafe_id:
            result.add(app_id)
    return result


def effective_policy(repo, row, *, eligible_ids=None):
    if not row:
        return None
    base = PreparationPolicy.model_validate_json(row[1])
    return base.model_copy(
        update={
            "application_ids": sorted(
                set(base.application_ids) | interest_ids(repo, row, eligible_ids=eligible_ids)
            )
        }
    )


def active_policy_row(repo):
    return repo.db.execute(
        "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()


def current_candidate_evidence_policy(queue, settings, timestamp):
    """Return the active unexpired evidence scope for the bound destination."""
    row = active_policy_row(queue.repo)
    if not row:
        raise QueueError("Current candidate evidence policy unavailable")
    policy = effective_policy(queue.repo, row)
    if (
        timestamp >= policy.expires_at
        or policy.master_document_id != settings.google_cv_document_id
        or policy.private_folder_id != settings.bridge_folder_id
    ):
        raise QueueError("Current candidate evidence policy does not cover this request")
    return row, policy


def candidate_evidence_policy(queue, settings, application_id, timestamp):
    row, policy = current_candidate_evidence_policy(queue, settings, timestamp)
    if application_id not in policy.application_ids:
        raise QueueError("Current candidate evidence policy does not cover this request")
    return row, policy


def candidate_evidence_policy_application_ids(queue, settings, timestamp):
    _, policy = current_candidate_evidence_policy(queue, settings, timestamp)
    return frozenset(policy.application_ids)


def authorise_interest(queue, settings, app_id, reference, *, expected_policy):
    """Atomic candidate decision; never rotate a policy or alter its evidence scope."""
    from ..models.application import State
    from .application_queue import STOP, SUBMISSION

    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        row = active_policy_row(repo)
        if not row:
            raise QueueError("Existing private evidence permission must be renewed first")
        policy = PreparationPolicy.model_validate_json(row[1])
        digest = fingerprint(policy.model_dump(mode="json"))
        if expected_policy != fingerprint([row[0], digest]):
            raise QueueError("Private preparation permission changed; refresh and review")
        if (
            policy.expires_at <= now()
            or policy.master_document_id != settings.google_cv_document_id
            or policy.private_folder_id != settings.bridge_folder_id
        ):
            raise QueueError("Existing private evidence permission must be renewed first")
        app, job = queue._editable(app_id)
        if (
            not job
            or re.match(r"^ncc\s+group(?:\s|$)", job.employer or "", re.I)
            or app.state in STOP | SUBMISSION | {State.FAILED, State.APPROVED}
            or app.materials_version
            or job.availability == "closed"
            or app.history_status in {"previously_submitted", "submission_unverified"}
        ):
            raise QueueError("This vacancy cannot be authorised for private preparation")
        if app_id not in interest_ids(repo, row):
            repo.event(
                app_id,
                "private_preparation_interest",
                {
                    "policy_id": row[0],
                    "policy_fingerprint": digest,
                    "hiringcafe_id": app.hiringcafe_id,
                    "reference": reference,
                },
            )
        if app.manual_priority != 100:
            repo.save(app.model_copy(update={"manual_priority": 100}))
            repo.event(
                app_id,
                "manual_priority",
                {
                    "previous": app.manual_priority,
                    "value": 100,
                    "reason": reference,
                },
            )
    return row[0]


def policy_for(queue, settings, request):
    from ..models.application import State
    from .application_queue import STOP, SUBMISSION

    row = queue.repo.db.execute(
        "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise QueueError("Candidate has not authorised automatic private preparation")
    policy = effective_policy(queue.repo, row)
    app = queue.repo.get(request.application_id)
    view = queue.view(app)
    if (
        policy.expires_at <= now()
        or app.state in STOP | SUBMISSION | {State.FAILED, State.APPROVED}
        or app.id not in policy.application_ids
        or policy.master_document_id != settings.google_cv_document_id
        or policy.private_folder_id != settings.bridge_folder_id
        or any(issue != "vacancy_unknown" for issue in view["issues"])
    ):
        raise QueueError("Current application or destination is outside private preparation policy")
    embedded = request.payload["preparation"]
    description = embedded["vacancy"].get("description")
    if not (description or "").strip() or description != view["vacancy"].description:
        raise QueueError("Preparation vacancy description missing or changed")
    if {record["id"] for record in embedded["evidence"]} - set(policy.evidence_ids):
        raise QueueError("Preparation request includes unapproved evidence")
    return row[0], policy


def ensure_document(repo, client, key, title, source=None, *, mime=DOC, content=None):
    """An unknown create outcome can only be reconciled by its exact operation key."""
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute(
            "SELECT file_id FROM bridge_operations WHERE operation_key=?", (key,)
        ).fetchone()
        if prior is None:
            db.execute("INSERT INTO bridge_operations VALUES (?,NULL)", (key,))
    if prior is None:
        if mime == DOC:
            identifier = client.create_document(key, title, source)
        elif content is not None:
            identifier = client.create_export_slot(key, title, mime, content)
        else:
            identifier = client.create_export_slot(key, title, mime)
    else:
        identifier = prior[0] or client.find_operation(key)
        if not identifier:
            raise QueueError("Bridge creation outcome is uncertain; retries require reconciliation")
    info = client.private(identifier, mime, in_folder=True)
    if info["name"] != title or identifier == source:
        raise QueueError("Recovered bridge document does not match its reservation")
    with repo.db as db:
        db.execute(
            "UPDATE bridge_operations SET file_id=? WHERE operation_key=?", (identifier, key)
        )
    return identifier


def export_slot_key(dispatch_id, extension):
    return fingerprint(["export-slot-v1", dispatch_id, extension])


def export_slots(repo, client, dispatch_id):
    slots = {}
    for extension, mime in MIMES.items():
        key = export_slot_key(dispatch_id, extension)
        identifier = ensure_document(
            repo, client, key, f"HiringCafe export {key}.{extension}", mime=mime
        )
        slots[extension] = {"file_id": identifier, "mime_type": mime}
    return slots


def local_export_bundle(repo, settings, client, dispatch, recovery):
    identifier = recovery["document_id"]
    revision = recovery["document_revision"]
    capture = settings.orchestration_directory / "captures" / dispatch["id"]
    capture.parent.mkdir(parents=True, exist_ok=True)
    if not capture.exists():
        blobs = client.capture_native_exports(identifier, revision)
        if not all(0 < len(value) <= 10 * 1024 * 1024 for value in blobs.values()):
            raise QueueError("Local capture returned an empty or oversized export")
        with TemporaryDirectory(dir=capture.parent) as temp:
            stage = Path(temp) / "capture"
            stage.mkdir()
            for extension, value in blobs.items():
                (stage / f"cv.{extension}").write_bytes(value)
            stage.rename(capture)
    bundle_path = capture / "pinned.json"
    previous = json.loads(bundle_path.read_text(encoding="utf-8")) if bundle_path.is_file() else {}
    files = {}
    for extension, mime in MIMES.items():
        content = (capture / f"cv.{extension}").read_bytes()
        key = export_slot_key(dispatch["id"], extension)
        export_id = ensure_document(
            repo, client, key, f"HiringCafe export {key}.{extension}", mime=mime, content=content
        )
        if extension in previous:
            pinned_revision = previous[extension]["revision_id"]
        else:
            metadata = client.call(
                "GET", f"{DRIVE}/{export_id}", params={"fields": "headRevisionId"}
            )
            pinned_revision = metadata["headRevisionId"]
        item = PinnedExport(
            file_id=export_id,
            revision_id=pinned_revision,
            mime_type=mime,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )
        files[extension] = item.model_dump(mode="json")
        if extension in previous and previous[extension] != files[extension]:
            raise QueueError("Stored capture no longer matches the pinned export bundle")
        if client.pinned_export(item) != content:
            raise QueueError("Pinned export differs from the local capture")
        if extension not in previous:
            previous[extension] = files[extension]
            safe_write(bundle_path, previous)
    if client.document(identifier).get("revisionId") != revision:
        raise QueueError("Native CV revision changed before the capture could be published")
    return files


def frozen_capture_id(repo, request, dispatch):
    recovery = request.payload["export_recovery"]
    previous_id = recovery.get("reuse_capture_dispatch_id")
    if previous_id is None:
        return dispatch["id"]
    previous = repo.db.execute(
        "SELECT d.payload,r.payload FROM bridge_dispatches d "
        "JOIN orchestration_requests r ON r.request_id=d.request_id WHERE d.id=?",
        (previous_id,),
    ).fetchone()
    if previous is None:
        raise QueueError("Previous frozen export dispatch was not found")
    old_dispatch, old_request = map(json.loads, previous)
    old_payload = old_request["payload"]
    if (
        old_payload.get("export_capture") != "local"
        or old_request["application_id"] != request.application_id
        or old_payload["expected_version"] != request.payload["expected_version"]
        or old_payload["preparation"] != request.payload["preparation"]
        or any(
            old_payload["export_recovery"][key] != recovery[key]
            for key in ("document_id", "document_revision")
        )
        or now() < datetime.fromisoformat(old_dispatch["lease_expires_at"])
    ):
        raise QueueError("Previous frozen exports do not match the expired preparation")
    return previous_id


def read_frozen_exports(settings, capture_id):
    path = settings.orchestration_directory / "captures" / capture_id / "pinned.json"
    if not path.is_file():
        raise QueueError("Previous pinned capture is unavailable")
    files = json.loads(path.read_text(encoding="utf-8"))
    if set(files) != set(MIMES):
        raise QueueError("Previous pinned capture is incomplete")
    return files


def retrieve_exports(
    repo, client, manifest, ats_report, dispatch, request, document, *, recovered_slots=None
):
    identifier = document.copy_identity.document_id
    revision = document.edited_revision
    if (
        manifest.dispatch_id != dispatch["id"]
        or manifest.application_id != request.application_id
        or manifest.materials_version != request.payload["expected_version"] + 1
        or manifest.document_id != identifier
        or manifest.document_revision != revision
        or manifest.ats_report_fingerprint != fingerprint(ats_report)
    ):
        raise QueueError("Export manifest does not match the dispatch, document or ATS report")
    slot_dispatch = recovered_slots or (
        frozen_capture_id(repo, request, dispatch)
        if request.payload.get("export_capture") == "local"
        else dispatch["id"]
    )
    for extension, item in manifest.files.items():
        saved = repo.db.execute(
            "SELECT file_id FROM bridge_operations WHERE operation_key=?",
            (export_slot_key(slot_dispatch, extension),),
        ).fetchone()
        if (
            saved != (item.file_id,)
            or item.mime_type != MIMES[extension]
            or item.sha256 != document.export_fingerprints[extension]
        ):
            raise QueueError("Export manifest differs from the reserved slots or sealed hashes")
    client.private(identifier, DOC, in_folder=True)
    if client.document(identifier).get("revisionId") != revision:
        raise QueueError("Native CV revision changed before export retrieval")
    blobs = {extension: client.pinned_export(item) for extension, item in manifest.files.items()}
    if client.document(identifier).get("revisionId") != revision:
        raise QueueError("Native CV revision changed during export retrieval")
    return blobs


def private_copy(queue, settings, client, request, dispatch_policy):
    version_id, policy = policy_for(queue, settings, request)
    if version_id != dispatch_policy:
        raise QueueError("Preparation policy changed after dispatch")
    embedded = request.payload["preparation"]
    expected = request.payload["expected_version"]
    recovery = request.payload.get("export_recovery")
    if recovery:
        from .native_cv import get_native

        existing = get_native(queue.repo, request.application_id, expected + 1)
        if (
            not existing["copy"]
            or existing["copy"]["document_id"] != recovery["document_id"]
            or client.document(recovery["document_id"]).get("revisionId")
            != recovery["document_revision"]
        ):
            raise QueueError("Recovery requires the unchanged, already-bound native CV")
    document = client.document(policy.master_document_id)
    if document.get("documentId") != policy.master_document_id or not document.get("revisionId"):
        raise QueueError("Protected master document could not be verified")
    source = master_source(document)
    if "master_source" in request.payload and request.payload["master_source"] != source:
        raise QueueError("Protected master differs from the preparation request")
    plan = CopyPlanInput(
        source_request_id=embedded["request_id"],
        master_document_id=policy.master_document_id,
        master_revision=document["revisionId"],
        source_fingerprint=source["fingerprint"],
        folder_id=policy.private_folder_id,
    )
    saved = plan_native(
        queue.repo, request.application_id, expected, policy.master_document_id, plan
    )
    key = fingerprint(["copy", request.application_id, expected + 1, embedded["request_id"]])
    operation = queue.repo.db.execute(
        "SELECT 1 FROM bridge_operations WHERE operation_key=?", (key,)
    ).fetchone()
    if saved["copy"]:
        if not operation:
            raise QueueError("Existing materials copy is reserved by a different workflow")
        verified = client.private(saved["copy"]["document_id"], DOC, in_folder=True)
        if verified["name"] != saved["title"]:
            raise QueueError("Bound copy title changed after reservation")
        return saved
    permit = begin_copy(queue.repo, request.application_id, expected + 1)
    if not permit["copy_permitted"] and not operation:
        raise QueueError("Copy reservation is uncertain or belongs to another workflow")
    identifier = ensure_document(queue.repo, client, key, saved["title"], policy.master_document_id)
    if client.document(policy.master_document_id).get("revisionId") != plan.master_revision:
        raise QueueError("Protected master changed while creating the private copy")
    identity = CopyIdentity(
        document_id=identifier,
        document_url=f"https://docs.google.com/document/d/{identifier}/edit",
        title=saved["title"],
        folder_id=client.folder,
        mime_type=DOC,
        private=True,
    )
    return bind_copy(queue.repo, request.application_id, expected + 1, identity)


def reserve_dispatch(repo, request, worker, remote_next_row, policy_id=None, *, hourly=False):
    timestamp = now()
    expiry = queued_request_expiry(request) if hourly else request_expiry(request)
    if timestamp >= expiry:
        raise QueueError("Bridge request has expired and must be reviewed before reissuing")
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1",
            (request.request_id,),
        ).fetchone()
        if prior:
            dispatch = json.loads(prior[0])
            state = dispatch_state(request, dispatch, prior[1], timestamp)
            if state not in {"queued", "awaiting_worker", "awaiting_claim"}:
                raise QueueError(f"Bridge dispatch cannot be reserved: {state}")
            if timestamp < datetime.fromisoformat(dispatch["lease_expires_at"]):
                if dispatch["worker"] != worker or dispatch["policy_id"] != policy_id:
                    raise QueueError("Bridge request is leased to another worker or policy")
                return dispatch
            db.execute(
                "UPDATE bridge_dispatches SET status='expired' WHERE id=?", (dispatch["id"],)
            )
        fence = dispatch["fence"] + 1 if prior else 1
        row = max(
            remote_next_row,
            db.execute("SELECT coalesce(max(sheet_row),1)+1 FROM bridge_dispatches").fetchone()[0],
        )
        lease = timestamp + timedelta(minutes=ACTIVE_PROCESSING_MINUTES)
        values = {
            "version": 1,
            "request_id": request.request_id,
            "request_fingerprint": request.request_fingerprint,
            "fence": fence,
            "worker": worker,
            "policy_id": policy_id,
            "row": row,
            "expires_at": expiry.isoformat(),
            "lease_expires_at": min(expiry, lease).isoformat(),
        }
        if hourly:
            values.update(version=2, lease_expires_at=expiry.isoformat(), claim_nonce=None)
        values["id"] = fingerprint(values)
        db.execute(
            "INSERT INTO bridge_dispatches VALUES (?,?,?,?,?,?)",
            (values["id"], request.request_id, fence, row, "reserved", json.dumps(values)),
        )
    return values


def publish(queue, settings, client, request, worker, *, hourly=False):
    if "typed_recovery" in request.payload:
        raise QueueError("Typed recovery dispatches are local only")
    client.check()
    client.check_header(REQUEST_TAB, REQUEST_COLUMNS)
    repo = queue.repo
    status = request_status(repo, request.request_id)
    if status in {"completed", "superseded"}:
        raise QueueError(f"Orchestration request is {status}")
    app = repo.get(request.application_id)
    job = queue.view(app)["vacancy"]
    if job is None or job.hiringcafe_id != request.hiringcafe_id or job.availability == "closed":
        raise QueueError("Bridge request refers to an unavailable or different vacancy")
    if request.kind == "suitability" and request.payload["vacancy_fingerprint"] != fingerprint(
        vacancy_payload(job)
    ):
        raise QueueError("Bridge suitability request refers to a changed vacancy")
    if request.kind == "screening" and hourly:
        from .screening_evidence import validate_screening_context

        validate_screening_context(queue, settings, request)
    policy_id = policy_for(queue, settings, request)[0] if request.kind == "preparation" else None
    dispatch = reserve_dispatch(
        repo, request, worker, len(client.values(REQUEST_TAB, "A:A")) + 1, policy_id, hourly=hourly
    )
    if (
        repo.db.execute(
            "SELECT status FROM bridge_dispatches WHERE id=?", (dispatch["id"],)
        ).fetchone()[0]
        == "published"
    ):
        return dispatch
    if dispatch.get("version") == 2 and dispatch.get("claim_nonce"):
        return publish_lease_grant(queue, settings, client, request, dispatch)
    response_key = fingerprint(["response-slot", dispatch["id"]])
    response_doc_id = ensure_document(
        repo, client, response_key, "HiringCafe response " + response_key
    )
    payload = {
        "request": request.model_dump(mode="json"),
        "dispatch": dispatch,
        "response_document_url": f"https://docs.google.com/document/d/{response_doc_id}/edit",
    }
    if request.kind == "preparation":
        payload["bound_native_copy"] = private_copy(queue, settings, client, request, policy_id)
        if request.payload.get("export_capture") == "local":
            recovery = request.payload.get("export_recovery")
            if not recovery:
                raise QueueError("Local capture requires an authorised final native CV revision")
            capture_id = frozen_capture_id(repo, request, dispatch)
            if capture_id == dispatch["id"]:
                payload["frozen_exports"] = local_export_bundle(
                    repo, settings, client, dispatch, recovery
                )
            else:
                files = read_frozen_exports(settings, capture_id)
                for extension, data in files.items():
                    item = PinnedExport.model_validate(data)
                    saved = repo.db.execute(
                        "SELECT file_id FROM bridge_operations WHERE operation_key=?",
                        (export_slot_key(capture_id, extension),),
                    ).fetchone()
                    if saved != (item.file_id,) or item.mime_type != MIMES[extension]:
                        raise QueueError("Previous capture differs from its reserved export files")
                    client.pinned_export(item)
                payload["frozen_exports"] = files
        else:
            payload["export_slots"] = export_slots(repo, client, dispatch["id"])
    key = fingerprint(["payload", dispatch["id"]])
    identifier = ensure_document(repo, client, key, "HiringCafe request " + key)
    queued = dispatch["version"] == 2 and dispatch["claim_nonce"] is None
    client.payload(identifier, payload)
    if now() >= datetime.fromisoformat(dispatch["lease_expires_at"]):
        raise QueueError("Bridge lease expired before publication")
    if policy_id and policy_for(queue, settings, request)[0] != policy_id:
        raise QueueError("Preparation policy changed before publication")
    cells = [
        1,
        request.request_id,
        request.request_fingerprint,
        request.kind,
        request.application_id,
        request.hiringcafe_id,
        request.created_at.isoformat(),
        f"https://docs.google.com/document/d/{identifier}/edit",
        fingerprint(payload),
        "queued" if queued else "pending",
        dispatch["id"],
        worker,
        dispatch["fence"],
        "" if queued else dispatch["lease_expires_at"],
        dispatch["expires_at"],
    ]
    client.put_row(REQUEST_TAB, dispatch["row"], cells)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published' WHERE id=?", (dispatch["id"],))
    return dispatch


def publish_lease_grant(queue, settings, client, request, dispatch):
    """Publish a separate immutable grant without changing the original offer."""
    if now() >= datetime.fromisoformat(dispatch["lease_expires_at"]):
        raise QueueError("Lease expired before grant publication; reconcile and retry")
    if (
        request.kind == "preparation"
        and policy_for(queue, settings, request)[0] != dispatch["policy_id"]
    ):
        raise QueueError("Preparation policy changed before grant publication")
    key = fingerprint(["lease-grant-v1", dispatch["id"], dispatch["claim_nonce"]])
    identifier = ensure_document(queue.repo, client, key, "HiringCafe lease grant " + key)
    grant = {"version": 1, "dispatch": dispatch}
    client.payload(identifier, grant)
    if now() >= datetime.fromisoformat(dispatch["lease_expires_at"]):
        raise QueueError("Lease expired during grant publication; reconcile and retry")
    with queue.repo.db as db:
        updated = db.execute(
            "UPDATE bridge_dispatches SET status='published' "
            "WHERE id=? AND status='reserved' AND payload=?",
            (dispatch["id"], json.dumps(dispatch)),
        ).rowcount
    if not updated:
        raise QueueError("Lease grant became stale before publication")
    return dispatch


def check_claim(repo, dispatch, response):
    row = repo.db.execute(
        "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
        "ORDER BY fence DESC LIMIT 1",
        (response.request_id,),
    ).fetchone()
    if not row or json.loads(row[0]) != dispatch or row[1] not in {"published", "completed"}:
        raise QueueError("Hosted response has a stale or unrecognised dispatch fence")
    if dispatch.get("version") == 2 and not dispatch.get("claim_nonce"):
        raise QueueError("Hosted dispatch has no active processing lease")
    if row[1] == "published" and (
        now() >= datetime.fromisoformat(dispatch["lease_expires_at"])
        or now() >= datetime.fromisoformat(dispatch["expires_at"])
    ):
        raise QueueError("Hosted response lease expired")


def initial_processing_minutes(settings, request, dispatch):
    """A fresh durable CV grant spans the next hourly AI review opportunity.

    Never renew an existing lease. A verified recovered capture awaiting final
    review also spans the next hourly review opportunity. Legacy, reviewed-only
    recovery, screening and suitability keep 30 minutes. Absolute request and
    preparation policy deadlines still cap every grant.
    """
    if (
        settings is not None
        and request.kind == "preparation"
        and dispatch.get("version") == 2
        and dispatch.get("fence", 0) > 1
        and dispatch.get("worker") == "hosted-chatgpt"
        and dispatch.get("claim_nonce") is None
    ):
        from .cv_recovery import active, journal_path
        from .orchestration import read_json

        prior = active(settings)
        if prior:
            entry = read_json(journal_path(settings, prior))
            verified = entry.get("verified", {})
            permit = verified.get("permit", {})
            if (
                entry.get("successor") == dispatch["id"]
                and entry.get("status") == "fence_reserved"
                and verified.get("status") == "capture_verified_review_missing"
                and verified.get("permit_fingerprint") == fingerprint(permit)
                and permit.get("request_id") == request.request_id
                and permit.get("policy_id") == dispatch.get("policy_id")
                and permit.get("dispatch_id") == prior
            ):
                return DURABLE_CV_PROCESSING_MINUTES
    if (
        settings is None
        or request.kind != "preparation"
        or dispatch.get("worker") != "hosted-chatgpt"
        or dispatch.get("fence") != 1
        or dispatch.get("version") != 2
        or dispatch.get("claim_nonce") is not None
        or any(
            k in request.payload for k in ("typed_recovery", "export_recovery", "export_capture")
        )
    ):
        return ACTIVE_PROCESSING_MINUTES
    from .cv_handoff import load_context, path, read_optional, validate_plan

    did = dispatch["id"]
    draft = read_optional(path(settings, did, "plans"))
    if not draft:
        return ACTIVE_PROCESSING_MINUTES
    cached = load_context(settings, did)
    c = cached["context"]
    if (
        c["offer"]["request_id"] != request.request_id
        or c["offer"]["dispatch_id"] != did
        or c["preparation"] != request.payload["preparation"]
        or c["policy_id"] != dispatch["policy_id"]
    ):
        raise QueueError("Durable CV processing window context changed")
    validate_plan(cached, draft)
    return DURABLE_CV_PROCESSING_MINUTES


def grant_hourly_claim(queue, settings, client, request, worker, dispatch):
    if dispatch.get("version") != 2 or dispatch["claim_nonce"] is not None:
        return False
    stamp = now()
    deadline = datetime.fromisoformat(dispatch["expires_at"])
    if dispatch["worker"] != worker or stamp >= deadline:
        return False
    repo = queue.repo
    slot = repo.db.execute(
        "SELECT file_id FROM bridge_operations WHERE operation_key=?",
        (fingerprint(["response-slot", dispatch["id"]]),),
    ).fetchone()
    if not slot or not slot[0]:
        return False
    client.private(slot[0], DOC, in_folder=True)
    try:
        claim = json.loads(client.text(slot[0]))
    except ValueError:
        return False
    if not isinstance(claim, dict):
        return False
    nonce = claim.get("claim_nonce")
    if (
        not isinstance(nonce, str)
        or not re.fullmatch(r"[0-9a-f]{64}", nonce)
        or claim != {"dispatch": dispatch, "claim_nonce": nonce}
    ):
        return False
    if request.kind == "screening":
        from .screening_evidence import validate_screening_context

        validate_screening_context(queue, settings, request, stamp)
    if request.kind == "preparation":
        policy_id, policy = policy_for(queue, settings, request)
        if policy_id != dispatch["policy_id"]:
            raise QueueError("Preparation policy changed before claim")
        deadline = min(deadline, policy.expires_at)
    minutes = initial_processing_minutes(settings, request, dispatch)
    lease = min(deadline, stamp + timedelta(minutes=minutes))
    revised = dispatch | {"claim_nonce": nonce, "lease_expires_at": lease.isoformat()}
    with repo.db as db:
        return (
            db.execute(
                "UPDATE bridge_dispatches SET payload=?,status='reserved' "
                "WHERE id=? AND status='published' AND payload=?",
                (json.dumps(revised), dispatch["id"], json.dumps(dispatch)),
            ).rowcount
            == 1
        )


def receive(queue, settings, client, wrapper, *, recovered_slots=None):
    if set(wrapper) != {"dispatch", "response"}:
        raise QueueError("Bridge response must carry its lease and response envelope")
    dispatch = wrapper["dispatch"]
    response = OrchestrationResponse.model_validate(wrapper["response"])
    repo = queue.repo
    if response.status != "completed":
        receipt = repo.db.execute(
            "SELECT payload FROM orchestration_responses WHERE response_id=? AND request_id=?",
            (response.response_id, response.request_id),
        ).fetchone()
        if receipt:
            archived = repo.db.execute(
                "SELECT payload FROM bridge_dispatches WHERE id=? AND request_id=?",
                (dispatch.get("id"), response.request_id),
            ).fetchone()
            if (
                archived
                and json.loads(archived[0]) == dispatch
                and OrchestrationResponse.model_validate_json(receipt[0]) == response
            ):
                return "replay"
            raise QueueError("Recorded bridge response differs from its archived dispatch")
    check_claim(repo, dispatch, response)
    if request_status(repo, response.request_id) == "completed":
        outcome = import_response(
            settings, queue, settings.orchestration_directory, response, bridge_verified=True
        )
        with repo.db as db:
            db.execute(
                "UPDATE bridge_dispatches SET status='completed' WHERE id=?", (dispatch["id"],)
            )
        return outcome
    request = OrchestrationRequest.model_validate_json(
        repo.db.execute(
            "SELECT payload FROM orchestration_requests WHERE request_id=?", (response.request_id,)
        ).fetchone()[0]
    )
    if response.kind == "preparation" and response.status == "completed":
        if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
            raise QueueError("Preparation policy was superseded before import")
        prepared = PreparationEnvelope.model_validate(response.payload)
        native = NativeHostedResponse.model_validate(prepared.native_response)
        document = native.native_document
        from .native_cv import get_native

        reserved = get_native(repo, request.application_id, request.payload["expected_version"] + 1)
        identity = document.copy_identity
        if (
            reserved["copy"] != identity.model_dump(mode="json")
            or document.master_document_id != reserved["master_document_id"]
            or document.master_revision != reserved["master_revision"]
            or document.source_fingerprint != reserved["source_fingerprint"]
            or native.source_request_id != reserved["source_request_id"]
            or identity.document_id == document.master_document_id
        ):
            raise QueueError("Native response does not identify the reserved private copy")
        if prepared.export_manifest is None:
            raise QueueError("Completed bridge preparation requires a pinned export manifest")
        recovery = request.payload.get("export_recovery")
        if recovery and (
            identity.document_id != recovery["document_id"]
            or document.edited_revision != recovery["document_revision"]
        ):
            raise QueueError("Recovery response changed the authorised native CV revision")
        if request.payload.get("export_capture") == "local":
            captured = read_frozen_exports(settings, frozen_capture_id(repo, request, dispatch))
            if captured != {
                ext: item.model_dump(mode="json")
                for ext, item in prepared.export_manifest.files.items()
            }:
                raise QueueError("Hosted manifest does not match the locally frozen exports")
        blobs = retrieve_exports(
            repo,
            client,
            prepared.export_manifest,
            prepared.ats_report,
            dispatch,
            request,
            document,
            recovered_slots=recovered_slots,
        )
        check_claim(repo, dispatch, response)
        if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
            raise QueueError("Preparation policy changed during export")
        destination = settings.orchestration_directory / "exports" / response.request_id
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if any(
                (destination / f"cv.{ext}").read_bytes() != value for ext, value in blobs.items()
            ):
                raise QueueError("Staged exports differ from the sealed Drive revisions")
        else:
            with TemporaryDirectory(dir=destination.parent) as temp:
                stage = Path(temp) / "validated"
                stage.mkdir()
                for ext, value in blobs.items():
                    (stage / f"cv.{ext}").write_bytes(value)
                validate_exports(native, stage)
                stage.rename(destination)
        if client.document(identity.document_id).get("revisionId") != document.edited_revision:
            raise QueueError("Native CV revision changed before registration")
        if policy_for(queue, settings, request)[0] != dispatch["policy_id"]:
            raise QueueError("Preparation policy changed before registration")
    check_claim(repo, dispatch, response)
    if response.status == "completed":
        outcome = "completed"
    elif request.kind in {"suitability", "screening"} and response.error_code in WORKER_RETRY_CODES:
        outcome = "retry_wait"
    else:
        outcome = "review_required"
    return import_response(
        settings,
        queue,
        settings.orchestration_directory,
        response,
        bridge_verified=True,
        dispatch_outcome=(outcome, dispatch["id"]),
    )


def read_hosted_response(queue, client, values):
    from urllib.parse import urlsplit

    from .candidate import reject_duplicate_keys

    cells = dict(zip(RESPONSE_COLUMNS, values, strict=True))
    parsed = urlsplit(str(cells["payload_document_url"]))
    parts = parsed.path.strip("/").split("/")
    if (
        parsed.scheme != "https"
        or parsed.netloc != "docs.google.com"
        or len(parts) not in {3, 4}
        or parts[:2] != ["document", "d"]
        or (len(parts) == 4 and parts[3] != "edit")
        or parts[2] in client.forbidden
    ):
        raise QueueError("Bridge response must point to a separate private payload document")
    response_slot = queue.repo.db.execute(
        "SELECT file_id FROM bridge_operations WHERE operation_key=?",
        (fingerprint(["response-slot", cells["dispatch_id"]]),),
    ).fetchone()
    if not response_slot or response_slot[0] != parts[2]:
        raise QueueError("Hosted response did not use its reserved private document")
    client.private(parts[2], DOC, in_folder=True)
    wrapper = json.loads(client.text(parts[2]), object_pairs_hook=reject_duplicate_keys)
    return validate_response_metadata(cells, wrapper)


def validate_response_metadata(cells, wrapper):
    response = OrchestrationResponse.model_validate(wrapper["response"])
    dispatch = wrapper["dispatch"]
    if (
        str(cells["schema_version"]) != "1"
        or cells["response_id"] != response.response_id
        or cells["request_id"] != response.request_id
        or cells["request_fingerprint"] != response.request_fingerprint
        or cells["response_kind"] != response.kind
        or datetime.fromisoformat(str(cells["published_at"])) != response.published_at
        or cells["payload_fingerprint"] != fingerprint(wrapper)
        or cells["processing_status"] != response.status
        or cells["error_code"] != (response.error_code or "")
        or cells["dispatch_id"] != dispatch["id"]
        or cells["worker"] != dispatch["worker"]
        or str(cells["fence"]) != str(dispatch["fence"])
    ):
        raise QueueError("Bridge response metadata and payload disagree")
    if set(wrapper) != {"dispatch", "response"}:
        raise QueueError("Bridge response must carry its lease and response envelope")
    return wrapper


def canonicalise_rejected_preparation(payload, dispatch_id):
    prepared = PreparationEnvelope.model_validate(payload)
    native = NativeHostedResponse.model_validate(prepared.native_response)
    ats = ATSReport.model_validate(prepared.ats_report)
    manifest = prepared.export_manifest
    if manifest is None or manifest.dispatch_id != dispatch_id:
        raise QueueError("Original preparation must have a manifest bound to its dispatch")
    if manifest.ats_report_fingerprint != fingerprint(prepared.ats_report):
        raise QueueError("Original ATS report does not match its sealed manifest")
    bind_bridge_ats_digest(ats, native, verified_manifest=True)
    raw_final = prepared.ats_report["final"]
    typed_final = ats.final.model_dump(mode="json")
    typed_digest = fingerprint(typed_final)
    if (
        native.native_document.final_ats_fingerprint != fingerprint(raw_final)
        or native.native_document.final_ats_fingerprint == typed_digest
        or raw_final != typed_final
    ):
        raise QueueError("Recovery requires an exact final ATS normalisation mismatch")
    draft = native.model_dump(mode="json", exclude={"response_fingerprint"})
    draft["native_document"]["final_ats_fingerprint"] = typed_digest
    resealed = seal_native(NativeHostedDraft.model_validate(draft)).model_dump(mode="json")
    report = ats.model_dump(mode="json")
    report["materials_fingerprint"] = fingerprint(resealed)
    return resealed, report, manifest


def recover_preparation(queue, settings, client, row, response_id):
    """Recover a sealed response locally under a new, private recovery dispatch."""
    client.check()
    client.check_header(RESPONSE_TAB, RESPONSE_COLUMNS)
    rows = client.values(RESPONSE_TAB, f"A{row}:M{row}")
    if len(rows) != 1:
        raise QueueError("Recovery response row is missing")
    original = read_hosted_response(queue, client, rows[0])
    response = OrchestrationResponse.model_validate(original["response"])
    old = original["dispatch"]
    repo = queue.repo
    if response.response_id != response_id or (response.kind, response.status) != (
        "preparation",
        "completed",
    ):
        raise QueueError("Recovery requires the exact completed preparation response")
    source = repo.db.execute(
        "SELECT payload FROM orchestration_requests WHERE request_id=?", (response.request_id,)
    ).fetchone()
    latest = repo.db.execute(
        "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
        "ORDER BY fence DESC LIMIT 1",
        (response.request_id,),
    ).fetchone()
    if not source or not latest or latest[1] != "published" or json.loads(latest[0]) != old:
        raise QueueError("Original preparation is missing, superseded or reassigned")
    request = OrchestrationRequest.model_validate_json(source[0])
    if (
        request.kind != response.kind
        or request.request_fingerprint != response.request_fingerprint
        or request.payload.get("export_capture")
        or old.get("version") not in {1, 2}
        or (old["version"] == 2 and not old.get("claim_nonce"))
        or not request.created_at
        <= response.published_at
        < min(
            datetime.fromisoformat(old["expires_at"]),
            datetime.fromisoformat(old["lease_expires_at"]),
        )
        or response.published_at > now()
    ):
        raise QueueError("Original response is outside its verified preparation dispatch")
    native, ats, manifest = canonicalise_rejected_preparation(response.payload, old["id"])
    policy_id, _ = policy_for(queue, settings, request)
    app = repo.get(request.application_id)
    directory = settings.orchestration_directory
    wrapper_digest = fingerprint(original)
    _, recovery = issue_request(
        repo,
        directory,
        app,
        "preparation",
        request.payload
        | {"typed_recovery": {"response_id": response_id, "sha256": wrapper_digest}},
    )
    if request_status(repo, recovery.request_id) == "completed":
        return {"status": "replay", "request_id": recovery.request_id}
    save = directory / "recovery" / response_id / "original.json"
    if (
        save.exists()
        and fingerprint(json.loads(save.read_text(encoding="utf-8"))) != wrapper_digest
    ):
        raise QueueError("Archived recovery response differs from the original")
    if not save.exists():
        safe_write(save, original)
    dispatch = reserve_dispatch(repo, recovery, "local-typed-recovery", 2, policy_id)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published' WHERE id=?", (dispatch["id"],))
    manifest_body = manifest.model_dump(mode="json") | {
        "dispatch_id": dispatch["id"],
        "ats_report_fingerprint": fingerprint(ats),
    }
    payload = PreparationEnvelope.model_validate(
        {
            "native_response": native,
            "ats_report": ats,
            "export_manifest": manifest_body,
        }
    ).model_dump(mode="json")
    body = response.model_dump(mode="json", exclude={"response_id"}) | {
        "request_id": recovery.request_id,
        "request_fingerprint": recovery.request_fingerprint,
        "published_at": now().isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    wrapper = {"dispatch": dispatch, "response": body | {"response_id": fingerprint(body)}}
    safe_write(save.with_name("recovered.json"), wrapper)
    status = receive(queue, settings, client, wrapper, recovered_slots=old["id"])
    return {"status": status, "request_id": recovery.request_id, "dispatch_id": dispatch["id"]}


def pull(queue, settings, client, *, dispatch_ids=None):
    from pydantic import ValidationError

    from ..integrations.hiringcafe import ProviderError

    client.check()
    client.check_header(RESPONSE_TAB, RESPONSE_COLUMNS)
    results = []
    for index, values in enumerate(client.values(RESPONSE_TAB, "A2:M"), 2):
        if not any(values):
            continue
        try:
            cells = dict(zip(RESPONSE_COLUMNS, values, strict=True))
            if dispatch_ids is not None and cells["dispatch_id"] not in dispatch_ids:
                continue
            # Completed responses and their dispatches are immutable local evidence.
            # Revalidate every sheet field against those exact bytes before skipping
            # already-imported private documents. Changed or unknown rows use full I/O.
            row = queue.repo.db.execute(
                "SELECT payload FROM orchestration_responses "
                "WHERE response_id=? AND request_id=? AND status='completed'",
                (cells["response_id"], cells["request_id"]),
            ).fetchone()
            archived = queue.repo.db.execute(
                "SELECT payload FROM bridge_dispatches WHERE id=? AND request_id=? "
                "AND status='completed'",
                (cells["dispatch_id"], cells["request_id"]),
            ).fetchone()
            if row and archived:
                wrapper = {"response": json.loads(row[0]), "dispatch": json.loads(archived[0])}
                # Bind URL to the same reserved document, as for a fresh response.
                slot = queue.repo.db.execute(
                    "SELECT file_id FROM bridge_operations WHERE operation_key=?",
                    (fingerprint(["response-slot", cells["dispatch_id"]]),),
                ).fetchone()
                if slot and cells["payload_document_url"] == (
                    f"https://docs.google.com/document/d/{slot[0]}/edit"
                ):
                    validate_response_metadata(cells, wrapper)
                    results.append({"row": index, "status": "replay"})
                    continue
            wrapper = read_hosted_response(queue, client, values)
            results.append({"row": index, "status": receive(queue, settings, client, wrapper)})
        except (
            KeyError,
            TypeError,
            ValueError,
            OSError,
            ValidationError,
            QueueError,
            ProviderError,
        ) as exc:
            results.append({"row": index, "status": "rejected", "reason": type(exc).__name__})
    return results


def worker_request_priority(request):
    """Order useful output first; FIFO within each category."""
    return (
        {"preparation": 0, "screening": 1, "suitability": 2}.get(request.kind, 3),
        request.created_at,
        request.request_id,
    )



def claim_probe_plan(queue, settings, requests):
    """Prefer signalled claims; rotate two fallback probes rather than scan every offer."""
    if settings is None:
        return None
    from .orchestration import read_json, safe_write

    directory = settings.orchestration_directory
    path = directory / "bridge-claim-probes.json"
    history = read_json(path) if path.exists() else {}
    candidates, hinted = [], []
    for request in requests:
        if request_status(queue.repo, request.request_id) != "pending":
            continue
        row = queue.repo.db.execute(
            "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
            "ORDER BY fence DESC LIMIT 1", (request.request_id,)
        ).fetchone()
        if not row or row[1] != "published":
            continue
        dispatch = json.loads(row[0])
        if dispatch_state(request, dispatch, row[1], now()) != "awaiting_claim":
            continue
        did = dispatch["id"]
        hint = directory / "worker-bridge-wake" / f"{did}-claim.json"
        try:
            signalled = (
                hint.is_file() and not hint.is_symlink()
                and read_json(hint) == {
                    "request_id": request.request_id, "dispatch_id": did, "kind": "claim"
                }
            )
        except (OSError, ValueError):
            signalled = False
        item = (history.get(did, ""), did)
        (hinted if signalled else candidates).append(item)
    chosen = [did for _, did in sorted(hinted)[:8]] + [
        did for _, did in sorted(candidates)[:2]
    ]
    # A receipt is a polling hint only; grants still verify the actual private claim.
    for did in chosen:
        history[did] = now().isoformat()
    safe_write(path, history)
    return set(chosen)

def sync_bridge(queue, settings, client, worker, identifiers=(), *, publish_pending=False):
    from pydantic import ValidationError

    from ..integrations.hiringcafe import ProviderError

    repo = queue.repo
    results = {"responses": pull(queue, settings, client), "publication": []}
    selected = list(identifiers)
    preparation_only = publish_pending == "preparation_only"
    if publish_pending:
        results["queue"] = []
        requests = [
            OrchestrationRequest.model_validate_json(payload)
            for (payload,) in repo.db.execute(
                "SELECT payload FROM orchestration_requests ORDER BY rowid"
            )
        ]
        if preparation_only:
            requests = [request for request in requests if request.kind == "preparation"]
        # Complete useful application work before issuing more preliminary work.
        # Preserve request identities, expiry, fencing and policy checks.
        from .freshness import rank as freshness_rank

        def publication_priority(request):
            app = repo.get(request.application_id)
            priority, created, identifier = worker_request_priority(request)
            return (
                priority,
                freshness_rank(queue.view(app)["vacancy"], getattr(queue, "now", None)),
                created,
                identifier,
            )

        requests.sort(key=publication_priority)
        probes = claim_probe_plan(queue, settings, requests)
        queued = []
        granted = []
        for request in requests:
            if "typed_recovery" in request.payload:
                continue
            if request.kind == "tracker_update" or request_status(repo, request.request_id) in {
                "completed",
                "superseded",
            }:
                continue
            # Do not spend a worker lease or publication slot on a superseded
            # suitability snapshot. The orchestration cycle issues a fresh
            # fingerprinted request when a current assessment is needed.
            if request.kind == "suitability":
                app = repo.get(request.application_id)
                job = queue.view(app)["vacancy"]
                if (
                    job is None
                    or job.hiringcafe_id != request.hiringcafe_id
                    or job.availability == "closed"
                    or request.payload["vacancy_fingerprint"] != fingerprint(vacancy_payload(job))
                ):
                    results["queue"].append(
                        {"request_id": request.request_id, "status": "stale_vacancy"}
                    )
                    continue
            if request.kind == "screening" and worker == "hosted-chatgpt":
                from .screening_evidence import validate_screening_context

                try:
                    validate_screening_context(queue, settings, request)
                except QueueError:
                    results["queue"].append(
                        {
                            "request_id": request.request_id,
                            "status": "screening_context_needs_refresh",
                        }
                    )
                    continue
            latest = repo.db.execute(
                "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
                "ORDER BY fence DESC LIMIT 1",
                (request.request_id,),
            ).fetchone()
            dispatch = json.loads(latest[0]) if latest else None
            state = dispatch_state(request, dispatch, latest[1] if latest else None, now())
            if not latest and now() < queued_request_expiry(request):
                state = "queued"
            if (
                state == "awaiting_claim"
                and len(granted) < 8
                and (probes is None or dispatch["id"] in probes)
            ):
                try:
                    if grant_hourly_claim(queue, settings, client, request, worker, dispatch):
                        # A claimed lease must be published ahead of new offers;
                        # otherwise the 30-minute lease may expire in the queue.
                        state = "queued"
                        granted.append(request.request_id)
                except (QueueError, ProviderError, OSError, ValidationError):
                    state = "claim_needs_attention"
            if state == "queued" and request.kind == "preparation":
                try:
                    policy_for(queue, settings, request)
                except QueueError:
                    state = "awaiting_policy"
            results["queue"].append({"request_id": request.request_id, "status": state})
            if state == "queued":
                queued.append(request.request_id)
        selected = list(dict.fromkeys([*granted, *selected, *queued]))[:8]
    for identifier in dict.fromkeys(selected):
        try:
            row = repo.db.execute(
                "SELECT payload FROM orchestration_requests WHERE request_id=?", (identifier,)
            ).fetchone()
            if not row:
                raise QueueError("Selected request is missing from local outbox")
            if request_status(repo, identifier) == "completed":
                continue
            request = OrchestrationRequest.model_validate_json(row[0])
            if preparation_only and request.kind != "preparation":
                continue
            if request.kind == "tracker_update":
                raise QueueError("Tracker update publication requires a separate workflow")
            result = publish(queue, settings, client, request, worker, hourly=bool(publish_pending))
            results["publication"].append({"request_id": identifier, "dispatch_id": result["id"]})
        except (QueueError, ProviderError, ValidationError, ValueError, OSError) as exc:
            results["publication"].append(
                {
                    "request_id": identifier,
                    "status": "blocked",
                    "reason": str(exc)
                    if isinstance(exc, (QueueError, ProviderError))
                    else type(exc).__name__,
                }
            )
    return results
