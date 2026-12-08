import json
import sqlite3
from hashlib import sha256
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.integrations.google_bridge import (
    DRIVE,
    EXPORT_SLOT_SEED,
    MIMES,
    GoogleBridge,
    ProviderError,
)
from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.materials import ATSReport, ATSStage
from hiringcafe_autoapply.models.native_cv import NativeHostedDraft, seal_native
from hiringcafe_autoapply.models.orchestration import ExportManifest, PinnedExport
from hiringcafe_autoapply.services.bridge import (
    canonicalise_rejected_preparation,
    export_slot_key,
    export_slots,
    frozen_capture_id,
    local_export_bundle,
    private_copy,
    retrieve_exports,
)
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
    QueueError,
)


def test_typed_recovery_reseals_only_exact_original_ats_binding():
    digest = fingerprint("fixture")
    stage = ATSStage(
        assessed_text_fingerprint=digest,
        source_text_fingerprint=digest,
        structure_score=80,
        keyword_match_rate=40,
        matched_keywords=[],
        missing_keywords=[],
        recommendations=[],
    ).model_dump(mode="json")
    stage["structure_score"] = 80
    native = seal_native(
        NativeHostedDraft.model_validate(
            {
                "source_request_id": digest,
                "cv_content": "Fixture",
                "claim_evidence": [{"text": "Fixture", "evidence_ids": ["fixture"]}],
                "native_document": {
                    "master_document_id": "master",
                    "master_revision": "one",
                    "source_fingerprint": digest,
                    "edited_revision": "two",
                    "copy_identity": {
                        "document_id": "copy",
                        "title": "Fixture",
                        "private": True,
                        "folder_id": "folder",
                        "mime_type": "application/vnd.google-apps.document",
                        "document_url": "https://docs.google.com/document/d/copy/edit",
                    },
                    "export_fingerprints": dict.fromkeys(MIMES, digest),
                    "final_ats_fingerprint": fingerprint(stage),
                },
            }
        )
    ).model_dump(mode="json")
    ats = {
        "provider": "ats_resume_checker",
        "source_request_id": digest,
        "job_description_fingerprint": digest,
        "materials_fingerprint": fingerprint(native),
        "initial": stage,
        "final": stage,
        "bullet_review": {"average_score": 80, "common_issues": [], "formula": "Fixture"},
    }
    manifest = {
        "version": 1,
        "dispatch_id": digest,
        "application_id": 1,
        "materials_version": 1,
        "document_id": "copy",
        "document_revision": "two",
        "ats_report_fingerprint": fingerprint(ats),
        "files": {
            ext: {
                "file_id": ext,
                "revision_id": "rev",
                "mime_type": mime,
                "size": 1,
                "sha256": digest,
            }
            for ext, mime in MIMES.items()
        },
    }
    payload = {"native_response": native, "ats_report": ats, "export_manifest": manifest}
    original = fingerprint(payload)
    resealed, report, exports = canonicalise_rejected_preparation(payload, digest)
    assert fingerprint(payload) == original
    assert resealed["native_document"]["final_ats_fingerprint"] == fingerprint(
        ATSReport.model_validate(ats).final.model_dump(mode="json")
    )
    assert report["materials_fingerprint"] == fingerprint(resealed)
    assert exports.model_dump(mode="json") == manifest
    with pytest.raises(QueueError, match="bound to its dispatch"):
        canonicalise_rejected_preparation(payload, "0" * 64)
    with pytest.raises(QueueError, match="sealed manifest"):
        canonicalise_rejected_preparation(
            payload
            | {
                "ats_report": ats
                | {
                    "final": stage
                    | {
                        "structure_score": 81,
                    }
                }
            },
            digest,
        )


@pytest.fixture
def repo():
    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        yield ApplicationRepository(db)


@pytest.fixture
def drive():
    return GoogleBridge(
        None,
        SimpleNamespace(
            bridge_workbook_id="book",
            bridge_folder_id="folder",
            google_spreadsheet_id="discovery",
            application_tracker_spreadsheet_id="tracker",
            google_cv_document_id="master",
        ),
    )


def test_pinned_revision_integrity_and_retry(drive, monkeypatch):
    data = b"synthetic export bytes"
    sealed = PinnedExport(
        file_id="export",
        revision_id="rev-2",
        mime_type=MIMES["pdf"],
        size=len(data),
        sha256=sha256(data).hexdigest(),
    )
    info = {
        "id": sealed.file_id,
        "mimeType": sealed.mime_type,
        "parents": [drive.folder],
        "ownedByMe": True,
        "shared": False,
        "permissions": [{"type": "user", "role": "owner"}],
    }
    metadata = {"id": "rev-2", "mimeType": sealed.mime_type, "size": str(len(data))}
    media = data
    head = "rev-2"
    patches = []
    base = f"{DRIVE}/export"

    def call(method, url, **kwargs):
        params = kwargs["params"]
        if method == "PATCH":
            assert url == base + "/revisions/rev-2"
            assert kwargs["json"] == {"keepForever": True}
            patches.append(url)
            metadata["keepForever"] = True
            raise ProviderError("Pin response interrupted after write")
        if params == {"alt": "media"}:
            if url.endswith("/revisions/rev-2"):
                assert metadata["keepForever"]
                return data
            return media
        if url.endswith("/revisions/rev-2"):
            return metadata.copy()
        if params == {"fields": "headRevisionId"}:
            return {"headRevisionId": head}
        return info

    monkeypatch.setattr(drive, "call", call)
    info["shared"] = True
    with pytest.raises(ProviderError, match="owner-only"):
        drive.pinned_export(sealed)
    info["shared"] = False
    metadata["id"] = "wrong"
    with pytest.raises(ProviderError, match="metadata"):
        drive.pinned_export(sealed)
    metadata["id"] = "rev-2"
    head = "rev-1"
    with pytest.raises(ProviderError, match="changed before pinning"):
        drive.pinned_export(sealed)
    head = "rev-2"
    media = data[:-1] + b"!"
    with pytest.raises(ProviderError, match="bytes"):
        drive.pinned_export(sealed)
    assert not patches
    media = data
    with pytest.raises(ProviderError, match="interrupted"):
        drive.pinned_export(sealed)
    head = "rev-3"
    assert drive.pinned_export(sealed) == data
    assert drive.pinned_export(sealed) == data
    assert len(patches) == 1


def test_export_slot_reconciliation_never_duplicates_uncertain_upload(repo):
    files = {}
    titles = {}
    creates = []

    def create(key, title, mime):
        creates.append(key)
        identifier = f"file-{len(creates)}"
        titles[identifier] = {"name": title, "mime": mime}
        if len(creates) == 1:
            raise ProviderError("Seed upload outcome unknown")
        files[key] = identifier
        return identifier

    def private(identifier, mime, *, in_folder):
        assert in_folder and titles[identifier]["mime"] == mime
        return titles[identifier]

    client = SimpleNamespace(create_export_slot=create, find_operation=files.get, private=private)
    with pytest.raises(ProviderError, match="unknown"):
        export_slots(repo, client, "dispatch")
    with pytest.raises(QueueError, match="uncertain"):
        export_slots(repo, client, "dispatch")
    assert len(creates) == 1
    files[creates[0]] = "file-1"
    slots = export_slots(repo, client, "dispatch")
    assert slots == export_slots(repo, client, "dispatch")
    assert len(creates) == 3


def test_slot_upload_contains_binary_seed(drive, monkeypatch):
    monkeypatch.setattr(drive, "private", lambda *_: None)

    def call(method, url, **kwargs):
        assert method == "POST" and "/upload/" in url
        assert kwargs["params"]["uploadType"] == "multipart"
        assert EXPORT_SLOT_SEED in kwargs["data"]
        assert b'"bridge_operation": "marker"' in kwargs["data"]
        return {"id": "new-slot"}

    monkeypatch.setattr(drive, "call", call)
    assert drive.create_export_slot("marker", "slot.docx", MIMES["docx"]) == "new-slot"


def test_local_capture_reuses_exact_bytes_after_interrupted_create(repo, tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    dispatch = {"id": "dispatch"}
    recovery = {"document_id": "copy", "document_revision": "edited"}
    captured = {ext: b"original " + ext.encode() for ext in MIMES}
    creates = {}
    keys = {}
    exports = []
    revision = "edited"

    def capture(identifier, required):
        assert (identifier, required) == ("copy", revision)
        exports.append(identifier)
        return captured

    def create(key, title, mime, data):
        identifier = f"id-{len(creates)}"
        creates[identifier] = (title, mime, data)
        keys[key] = identifier
        if len(creates) == 1:
            raise ProviderError("Upload succeeded but response was lost")
        return identifier

    def private(identifier, mime, *, in_folder):
        title, expected, _ = creates[identifier]
        assert mime == expected and in_folder
        return {"name": title}

    def pinned(item):
        assert item.revision_id == "uploaded"
        data = creates[item.file_id][2]
        assert item.sha256 == sha256(data).hexdigest()
        return data

    client = SimpleNamespace(
        capture_native_exports=capture,
        create_export_slot=create,
        find_operation=keys.get,
        private=private,
        call=lambda *args, **kwargs: {"headRevisionId": "uploaded"},
        document=lambda _: {"revisionId": revision},
        pinned_export=pinned,
    )
    with pytest.raises(ProviderError, match="response was lost"):
        local_export_bundle(repo, settings, client, dispatch, recovery)
    sealed = local_export_bundle(repo, settings, client, dispatch, recovery)
    assert local_export_bundle(repo, settings, client, dispatch, recovery) == sealed
    assert len(creates) == 3 and exports == ["copy"]
    assert {ext: sealed[ext]["sha256"] for ext in sealed} == {
        ext: sha256(data).hexdigest() for ext, data in captured.items()
    }
    revision = "changed"
    with pytest.raises(QueueError, match="changed before"):
        local_export_bundle(repo, settings, client, dispatch, recovery)


def test_native_capture_guards_revision_during_export(drive, monkeypatch):
    revisions = iter(("edited", "changed"))
    monkeypatch.setattr(drive, "private", lambda *args, **kwargs: None)
    monkeypatch.setattr(drive, "document", lambda _: {"revisionId": next(revisions)})
    monkeypatch.setattr(drive, "call", lambda *args, **kwargs: b"export")
    with pytest.raises(ProviderError, match="changed during local capture"):
        drive.capture_native_exports("copy", "edited")


def test_reissue_can_only_reuse_matching_expired_capture(repo):
    recovery = {"document_id": "copy", "document_revision": "edited"}
    old_payload = {
        "export_capture": "local",
        "export_recovery": recovery,
        "expected_version": 5,
        "preparation": {"evidence": ["fixture"]},
    }
    with repo.db as db:
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)",
            ("previous", json.dumps({"application_id": 1, "payload": old_payload})),
        )
        db.execute(
            "INSERT INTO bridge_dispatches VALUES (?,?,?,?,?,?)",
            (
                "pinned",
                "previous",
                1,
                2,
                "published",
                json.dumps({"lease_expires_at": "2000-01-01T00:00:00+00:00"}),
            ),
        )
    request = SimpleNamespace(
        application_id=1,
        payload=old_payload
        | {
            "export_recovery": recovery | {"reuse_capture_dispatch_id": "pinned"},
        },
    )
    assert frozen_capture_id(repo, request, {"id": "new"}) == "pinned"
    request.payload["export_recovery"]["document_revision"] = "changed"
    with pytest.raises(QueueError, match="do not match"):
        frozen_capture_id(repo, request, {"id": "new"})


@pytest.mark.parametrize("bound", [None, {"document_id": "original-copy"}])
def test_export_recovery_refuses_to_create_replacement_or_use_changed_revision(monkeypatch, bound):
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.policy_for", lambda *_: (1, object()))
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.native_cv.get_native", lambda *_: {"copy": bound}
    )
    queue = SimpleNamespace(repo=object())
    client = SimpleNamespace(document=lambda _: {"revisionId": "changed"})
    request = SimpleNamespace(
        application_id=1,
        payload={
            "expected_version": 5,
            "preparation": {},
            "export_recovery": {"document_id": "original-copy", "document_revision": "stable"},
        },
    )
    with pytest.raises(QueueError, match="already-bound"):
        private_copy(queue, None, client, request, 1)


def test_manifest_checks_binding_slots_and_native_revision(repo):
    dispatch = {"id": fingerprint("dispatch")}
    files = {
        ext: {
            "file_id": ext,
            "revision_id": "r",
            "mime_type": mime,
            "size": 4,
            "sha256": fingerprint(ext),
        }
        for ext, mime in MIMES.items()
    }
    ats = {"example": "ATS"}
    body = {
        "version": 1,
        "dispatch_id": dispatch["id"],
        "application_id": 1,
        "materials_version": 6,
        "document_id": "copy",
        "document_revision": "edited",
        "ats_report_fingerprint": fingerprint(ats),
        "files": files,
    }
    manifest = ExportManifest.model_validate(body)
    request = SimpleNamespace(application_id=1, payload={"expected_version": 5})
    document = SimpleNamespace(
        copy_identity=SimpleNamespace(document_id="copy"),
        edited_revision="edited",
        export_fingerprints={ext: item["sha256"] for ext, item in files.items()},
    )
    downloads = []
    revisions = iter(("old", "edited", "changed", "edited", "edited"))

    def download(item):
        downloads.append(item.file_id)
        return item.file_id.encode()

    client = SimpleNamespace(
        private=lambda *args, **kwargs: None,
        document=lambda _: {"revisionId": next(revisions)},
        pinned_export=download,
    )
    with repo.db as db:
        for ext in files:
            db.execute(
                "INSERT INTO bridge_operations VALUES (?,?)",
                (export_slot_key(dispatch["id"], ext), ext),
            )
    with pytest.raises(ValidationError, match="distinct"):
        ExportManifest.model_validate(body | {"files": files | {"docx": files["pdf"]}})
    swapped = files | {"docx": files["docx"] | {"file_id": "wrong-slot"}}
    with pytest.raises(QueueError, match="reserved slots"):
        retrieve_exports(
            repo,
            client,
            ExportManifest.model_validate(body | {"files": swapped}),
            ats,
            dispatch,
            request,
            document,
        )
    with pytest.raises(QueueError, match="ATS"):
        retrieve_exports(repo, client, manifest, {}, dispatch, request, document)
    with pytest.raises(QueueError, match="before export"):
        retrieve_exports(repo, client, manifest, ats, dispatch, request, document)
    assert not downloads
    with pytest.raises(QueueError, match="during export"):
        retrieve_exports(repo, client, manifest, ats, dispatch, request, document)
    assert retrieve_exports(repo, client, manifest, ats, dispatch, request, document) == {
        ext: ext.encode() for ext in files
    }
