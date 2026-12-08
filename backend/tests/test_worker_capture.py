"""Local capture retries and private-slot integrity."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.integrations.google_bridge import EXPORT_SLOT_SEED, MIMES
from hiringcafe_autoapply.services.worker_capture import freeze, upload_exact
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.mark.parametrize(
    "issues,allowed", [(["vacancy_unknown"], True), (["history_unknown"], False)]
)
def test_capture_reuses_private_policy_without_requiring_employer_form(
    monkeypatch, issues, allowed
):
    from hiringcafe_autoapply.models.application import State
    from hiringcafe_autoapply.services import worker_capture as w

    app = SimpleNamespace(id=1, state=State.QUEUED, materials_version=None, approved_version=None)
    job = SimpleNamespace(employer="Synthetic Labs", description="Python tests")
    request = SimpleNamespace(
        kind="preparation",
        application_id=1,
        payload={
            "expected_version": 0,
            "preparation": {
                "request_id": "source",
                "vacancy": {"description": job.description},
                "evidence": [{"id": "project"}],
            },
        },
    )
    dispatch = {
        "id": "dispatch",
        "worker": "hosted-chatgpt",
        "version": 2,
        "claim_nonce": "synthetic",
        "policy_id": 9,
    }

    class Database:
        def close(self):
            pass

        def execute(self, sql, args=()):
            if "orchestration_requests" in sql:
                result = ("request",)
            elif "bridge_dispatches" in sql:
                result = (json.dumps(dispatch), "published")
            elif "bridge_policies" in sql:
                result = (9, "{}")
            else:
                result = (args[0],)
            return SimpleNamespace(fetchone=lambda: result)

    repo = SimpleNamespace(db=Database(), get=lambda _: app)
    queue = SimpleNamespace(repo=repo, view=lambda _: {"vacancy": job, "issues": issues})
    settings = SimpleNamespace(
        application_database_path="app",
        database_path="jobs",
        candidate_database_path="candidate",
        assessment_max_age_days=1,
        google_cv_document_id="master",
        bridge_folder_id="folder",
    )
    policy = SimpleNamespace(
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        application_ids={1},
        master_document_id="master",
        private_folder_id="folder",
        evidence_ids={"project"},
    )
    monkeypatch.setattr(w, "read_only", lambda _: Database())
    monkeypatch.setattr(w, "ApplicationRepository", lambda _: repo)
    monkeypatch.setattr(w, "VacancyCatalog", lambda _: None)
    monkeypatch.setattr(w, "CandidateRepository", lambda _: None)
    monkeypatch.setattr(w, "CandidateCatalog", lambda _: None)
    monkeypatch.setattr(w, "ApplicationQueue", lambda *_, **__: queue)
    monkeypatch.setattr(
        w, "OrchestrationRequest", SimpleNamespace(model_validate_json=lambda _: request)
    )
    monkeypatch.setattr(w, "request_status", lambda *_: "pending")
    monkeypatch.setattr(w, "check_claim", lambda *_: None)
    monkeypatch.setattr(
        w,
        "get_native",
        lambda *_: {
            "copy": {"document_id": "copy"},
            "source_request_id": "source",
            "master_revision": "master-revision",
        },
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.effective_policy", lambda *_: policy)
    if allowed:
        assert (
            w.authorised_capture(settings, "request", "dispatch", "edited")["document_id"] == "copy"
        )
    else:
        with pytest.raises(QueueError, match="outside private preparation policy"):
            w.authorised_capture(settings, "request", "dispatch", "edited")


class Slot:
    forbidden = {"master"}

    def __init__(self, content=EXPORT_SLOT_SEED):
        self.content = content
        self.head = "original"
        self.uploads = 0

    def private(self, identifier, mime, *, in_folder):
        assert identifier == "slot" and in_folder

    def call(self, method, url, **options):
        if method == "PATCH":
            self.uploads += 1
            self.content = options["data"]
            self.head = "uploaded"
            return {"id": "slot", "headRevisionId": self.head}
        if options.get("binary"):
            return self.content
        return {"headRevisionId": self.head}

    def pinned_export(self, item):
        assert item.revision_id == self.head
        assert item.sha256 == sha256(self.content).hexdigest()
        return self.content


def test_upload_seed_then_replay_identical_bytes():
    client = Slot()
    guard = lambda: None  # noqa: E731
    first = upload_exact(client, "slot", "application/pdf", b"cv", guard)
    assert first["sha256"] == sha256(b"cv").hexdigest()
    assert upload_exact(client, "slot", "application/pdf", b"cv", guard) == first
    assert client.uploads == 1


def test_conflicting_slot_not_overwritten():
    client = Slot(b"another revision")
    with pytest.raises(QueueError, match="conflicting"):
        upload_exact(client, "slot", "application/pdf", b"cv", lambda: None)
    assert client.uploads == 0


def test_protected_slot_and_expired_lease_do_not_write():
    client = Slot()
    with pytest.raises(QueueError, match="Protected"):
        upload_exact(client, "master", "application/pdf", b"cv", lambda: None)

    def expired():
        raise QueueError("Lease expired")

    with pytest.raises(QueueError, match="expired"):
        upload_exact(client, "slot", "application/pdf", b"cv", expired)
    assert client.uploads == 0


def test_capture_is_stable_and_revision_bound(tmp_path):
    class Capture:
        calls = 0

        def capture_native_exports(self, identifier, revision):
            self.calls += 1
            return {ext: ext.encode() for ext in MIMES}

    client = Capture()
    folder = tmp_path / "bytes"
    scope = {"document_id": "copy", "revision": "rev-1"}
    one = freeze(folder, client, scope)
    assert freeze(folder, client, scope) == one
    assert client.calls == 1
    with pytest.raises(QueueError, match="conflicts"):
        freeze(folder, client, scope | {"revision": "rev-2"})
    (folder / "cv.pdf").write_bytes(b"changed")
    with pytest.raises(QueueError, match="conflicts"):
        freeze(folder, client, scope)


def test_recheck_replaces_only_exact_previous_verified_revision():
    client = Slot(b"original bytes")
    guard = lambda: None  # noqa: E731
    from hiringcafe_autoapply.models.orchestration import PinnedExport

    old = PinnedExport(
        file_id="slot",
        revision_id="original",
        mime_type="application/pdf",
        size=len(client.content),
        sha256=sha256(client.content).hexdigest(),
    )
    refreshed = upload_exact(
        client, "slot", "application/pdf", b"new bytes", guard, previous_pin=old
    )
    assert refreshed["revision_id"] == "uploaded"
    assert upload_exact(
        client, "slot", "application/pdf", b"new bytes", guard, previous_pin=old
    ) == refreshed
    assert client.uploads == 1
    with pytest.raises(QueueError, match="conflicting"):
        upload_exact(
            client, "slot", "application/pdf", b"not captured", guard, previous_pin=old
        )
    assert client.uploads == 1
