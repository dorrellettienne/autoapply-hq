import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_bridge import repo, request  # noqa: F401

from hiringcafe_autoapply.integrations.google_bridge import MIMES
from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services import cv_recovery as r
from hiringcafe_autoapply.services.bridge import check_claim, reserve_dispatch
from hiringcafe_autoapply.services.orchestration import safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def expired(repo, monkeypatch):  # noqa: F811
    stamp = datetime.now(UTC)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.now", lambda: stamp)
    item = request(stamp, kind="preparation")
    with repo.db as db:
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)",
            (item.request_id, item.model_dump_json()),
        )
        db.execute(
            "INSERT INTO bridge_policies VALUES (NULL,?,1)",
            (json.dumps({"expires_at": (stamp + timedelta(days=1)).isoformat()}),),
        )
    old = reserve_dispatch(repo, item, "hosted-chatgpt", 2, 1, hourly=True)
    old.update(claim_nonce="c" * 64, lease_expires_at=(stamp + timedelta(minutes=30)).isoformat())
    with repo.db as db:
        db.execute(
            "UPDATE bridge_dispatches SET status='published',payload=? WHERE id=?",
            (json.dumps(old), old["id"]),
        )
    permit = {
        "request_id": item.request_id,
        "dispatch_id": old["id"],
        "application_id": item.application_id,
        "policy_id": 1,
    }
    verified = {
        "status": "reviewed_capture_verified",
        "permit": permit,
        "permit_fingerprint": fingerprint(permit),
    }
    return SimpleNamespace(
        repo=repo, item=item, old=old, verified=verified, stamp=stamp + timedelta(minutes=31)
    )


def test_expired_fence_can_only_be_replaced_by_new_unclaimed_fence(expired):
    x = expired
    with pytest.raises(QueueError, match="expired first"):
        r.reserve_reviewed_fence(
            x.repo, x.item, x.old, x.verified, 3, x.stamp - timedelta(minutes=2)
        )
    new = r.reserve_reviewed_fence(x.repo, x.item, x.old, x.verified, 3, x.stamp)
    assert new["fence"] == 2 and new["id"] != x.old["id"] and new["claim_nonce"] is None
    assert new["expires_at"] == x.old["expires_at"]
    assert x.repo.db.execute(
        "SELECT payload,status FROM bridge_dispatches WHERE id=?", (x.old["id"],)
    ).fetchone() == (json.dumps(x.old), "expired")
    with pytest.raises(QueueError, match="stale"):
        check_claim(x.repo, x.old, x.item)
    with pytest.raises(QueueError, match="Latest fence"):
        r.reserve_reviewed_fence(x.repo, x.item, x.old, x.verified, 4, x.stamp)


def test_changed_policy_permit_and_deadline_fail_closed(expired):
    x = expired
    bad = x.verified | {"permit_fingerprint": "a" * 64}
    with pytest.raises(QueueError, match="permit"):
        r.reserve_reviewed_fence(x.repo, x.item, x.old, bad, 3, x.stamp)
    with pytest.raises(QueueError, match="expired first"):
        r.reserve_reviewed_fence(x.repo, x.item, x.old, x.verified, 3, x.stamp + timedelta(days=4))
    with x.repo.db as db:
        db.execute("UPDATE bridge_policies SET active=0")
    with pytest.raises(QueueError, match="policy"):
        r.reserve_reviewed_fence(x.repo, x.item, x.old, x.verified, 3, x.stamp)
    assert x.repo.db.execute("SELECT count(*) FROM bridge_dispatches").fetchone()[0] == 1


def fixture_capture(path):
    path.mkdir()
    files = {}
    for ext, mime in MIMES.items():
        data = f"Synthetic {ext} bytes".encode()
        (path / f"cv.{ext}").write_bytes(data)
        files[ext] = {
            "file_id": f"file-{ext}",
            "revision_id": f"revision-{ext}",
            "mime_type": mime,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    receipt = {"document_id": "document", "document_revision": "revision", "files": files}
    safe_write(
        path / "capture.json",
        {
            "document_id": "document",
            "revision": "revision",
            "sha256": {k: v["sha256"] for k, v in files.items()},
        },
    )
    return receipt


def test_capture_clone_is_exact_idempotent_and_refuses_tampering(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    receipt = fixture_capture(source)
    assert r.clone_frozen_capture(source, target, receipt)["status"] == "frozen_capture_reused"
    assert r.verify_bytes(source, receipt) == r.verify_bytes(target, receipt)
    r.clone_frozen_capture(source, target, receipt)
    (target / "cv.pdf").write_bytes(b"changed")
    with pytest.raises(QueueError, match="differs"):
        r.clone_frozen_capture(source, target, receipt)
    assert (target / "cv.pdf").read_bytes() == b"changed"
    (source / "cv.txt").write_bytes(b"changed")
    with pytest.raises(QueueError, match="differs"):
        r.verify_bytes(source, receipt)


def test_unreviewed_capture_never_stages(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    with pytest.raises(QueueError, match="complete verified"):
        r.stage(settings, "b" * 64, {"status": "capture_verified_review_missing"})
    assert r.active(settings) is None


def test_no_publication_requires_exact_old_claim(monkeypatch):
    dispatch = {
        "id": "b" * 64,
        "claim_nonce": "c" * 64,
        "lease_expires_at": "expired",
        "expires_at": "deadline",
    }
    offer = dispatch | {"claim_nonce": None, "lease_expires_at": "deadline"}
    monkeypatch.setattr(r, "reserved_file", lambda *_: "response-slot")
    queue = SimpleNamespace(repo=None)
    client = SimpleNamespace(
        check=lambda: None,
        check_header=lambda *_: None,
        values=lambda *_: [],
        forbidden=set(),
        private=lambda *a, **k: None,
        text=lambda _: json.dumps({"dispatch": offer, "claim_nonce": "c" * 64}),
    )
    r.verify_no_publication(queue, client, dispatch)
    client.text = lambda _: json.dumps({"dispatch": dispatch, "response": {}})
    with pytest.raises(QueueError, match="ambiguous"):
        r.verify_no_publication(queue, client, dispatch)
    client.values = lambda *_: [[None] * 10 + [dispatch["id"]]]
    with pytest.raises(QueueError, match="row exists"):
        r.verify_no_publication(queue, client, dispatch)


@pytest.mark.parametrize("missing_review", [False, True])
def test_runner_recovery_continuation_reuses_exact_capture_and_review(
    expired, tmp_path, monkeypatch, missing_review
):
    x = expired
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    queue = SimpleNamespace(repo=x.repo)
    # Expire the old lease against the real current time, not just a simulated stamp.
    x.old["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with x.repo.db as db:
        db.execute("UPDATE bridge_dispatches SET payload=?", (json.dumps(x.old),))
    did = x.old["id"]
    rid = x.item.request_id
    old_root = tmp_path / "worker-captures" / did
    old_root.mkdir(parents=True)
    captured = fixture_capture(old_root / "bytes")
    safe_write(old_root / "receipt.json", captured)
    original = {"offer": {"dispatch_id": did, "request_id": rid}, "original_text": "Baseline"}
    safe_write(
        r.handoff.path(settings, did, "contexts"),
        {
            "context": original,
            "context_fingerprint": fingerprint(original),
            "checked_at": datetime.now(UTC).isoformat(),
        },
    )
    review = {"fixture": "exact previously completed review"}
    if missing_review:
        x.verified["status"] = "capture_verified_review_missing"
        safe_write(
            r.handoff.path(settings, did, "plans"), {"context_fingerprint": fingerprint(original)}
        )
        safe_write(
            r.handoff.path(settings, did, "edits"), {"revision": captured["document_revision"]}
        )
        safe_write(r.handoff.path(settings, did, "ai-contexts"), {"offer": original["offer"]})
        r.handoff.record(settings, rid, did, "review_required", reason="lease_expired")
    else:
        safe_write(r.handoff.path(settings, did, "reviews"), review)
    monkeypatch.setattr(r, "verify_source", lambda *a, **kw: x.verified)
    monkeypatch.setattr(r, "signal_bridge", lambda *a: None)
    assert (
        r.stage(settings, did, x.verified, allow_missing_review=missing_review)["status"]
        == "recovery_staged"
    )
    assert (
        r.stage(settings, did, x.verified, allow_missing_review=missing_review)["status"]
        == "recovery_already_staged"
    )
    assert r.handoff.status_report(settings)["status"] == "cv_recovery_pending"
    client = SimpleNamespace(
        values=lambda *a: [], private=lambda *a, **kw: None, text=lambda *a: ""
    )
    counts = {"publish_offer": 0, "claim": 0, "capture": 0, "publish": 0}
    monkeypatch.setattr(r, "reserved_file", lambda *_: "synthetic-file")

    def publish_offer(*a, **kw):
        counts["publish_offer"] += 1
        _, successor, _ = r.latest(queue, rid)
        with x.repo.db as db:
            db.execute(
                "UPDATE bridge_dispatches SET status='published' WHERE id=?", (successor["id"],)
            )

    def claim(*a, **kw):
        counts["claim"] += 1
        _, successor, _ = r.latest(queue, rid)
        successor.update(
            claim_nonce="d" * 64,
            lease_expires_at=(datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
        )
        with x.repo.db as db:
            db.execute(
                "UPDATE bridge_dispatches SET payload=? WHERE id=?",
                (json.dumps(successor), successor["id"]),
            )

    def capture(*a):
        counts["capture"] += 1
        successor = a[-2]
        assert r.verify_bytes(
            tmp_path / "worker-captures" / successor / "bytes", captured
        ) == r.verify_bytes(old_root / "bytes", captured)
        assert a[-1] == captured["document_revision"]

    def seal(*a):
        assert a[-1] == review
        body = {"response_id": "f" * 64}
        safe_write(tmp_path / "worker-captures" / a[3] / "sealed-cv-response.json", body)
        return body

    def publish(*a):
        counts["publish"] += 1
        return {"status": "private_response_published_and_read_back", "row": 2}

    monkeypatch.setattr(r, "publish_offer", publish_offer)
    monkeypatch.setattr(r, "check_offer", claim)
    monkeypatch.setattr(r, "verify_grant", lambda *a: {"status": "lease_verified"})
    monkeypatch.setattr(r, "capture", capture)
    monkeypatch.setattr(r, "seal_completed", seal)
    monkeypatch.setattr(r, "publish", publish)
    assert r.advance(queue, settings, client)["status"] == "recovery_offer_published"
    assert r.advance(queue, settings, client)["status"] == "recovery_claim_written"
    result = r.advance(queue, settings, client)
    if missing_review:
        assert result["status"] == "capture_ready"
        successor = result["dispatch_id"]
        assert r.active(settings) is None
        assert r.handoff.current(settings) == successor
        assert not r.handoff.path(settings, successor, "reviews").exists()
        assert counts == {"publish_offer": 1, "claim": 1, "capture": 1, "publish": 0}
        assert r.handoff.load_context(settings, did)["context"] == original
        return
    assert result["status"] == "recovery_published"
    assert r.advance(queue, settings, client)["status"] == "recovery_awaiting_registration"
    with x.repo.db as db:
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,'completed','{}')",
            (result["response_id"], rid),
        )
    assert r.advance(queue, settings, client)["status"] == "registered"
    assert r.active(settings) is None
    assert counts == {"publish_offer": 1, "claim": 1, "capture": 1, "publish": 1}
    assert r.handoff.load_context(settings, did)["context"] == original
    assert (
        x.repo.db.execute(
            "SELECT max(fence) FROM bridge_dispatches WHERE request_id=?", (rid,)
        ).fetchone()[0]
        == 2
    )


@pytest.fixture
def reissue_case(repo, tmp_path, monkeypatch):  # noqa: F811
    from hiringcafe_autoapply.models.job import Job
    from hiringcafe_autoapply.services.orchestration import issue_request

    stamp = datetime.now(UTC)
    with repo.db as db:
        app = repo.create("fixture", r.State.QUEUED, None)
        app = app.model_copy(update={"history_status": "clear"})
        repo.save(app)
    job = Job(
        hiringcafe_id="fixture",
        employer="Example",
        title="Engineer",
        discovery_source="public",
        description="Engineer",
        availability="open",
    )
    evidence = [
        {
            "id": k,
            "verification": "self_reported",
            "record": {"id": k, "verification": "self_reported"},
        }
        for k in ("a", "b")
    ]
    body = {
        "version": 1,
        "application_id": app.id,
        "vacancy": job.model_dump(mode="json"),
        "candidate_fingerprint": None,
        "evidence": evidence[:1],
        "requested_materials": ["cv"],
        "questions": [],
    }
    digest = fingerprint(body)
    prepared = r.PreparationRequest.model_validate(
        body | {"request_id": digest, "request_fingerprint": digest}
    )
    with repo.db as db:
        db.execute(
            "INSERT INTO application_requests VALUES (?,?,?)",
            (digest, app.id, prepared.model_dump_json()),
        )
        db.execute(
            "INSERT INTO application_native_cvs(application_id,materials_version,plan,document_id) "
            "VALUES (?,?,?,?)",
            (app.id, 1, json.dumps({"source_request_id": digest}), "old-doc"),
        )
    _, item = issue_request(
        repo,
        tmp_path,
        app,
        "preparation",
        {"preparation": prepared.model_dump(mode="json"), "expected_version": 0},
    )
    old = reserve_dispatch(repo, item, "hosted-chatgpt", 2, 1, hourly=True)
    old.update(claim_nonce="c" * 64, lease_expires_at=(stamp - timedelta(seconds=1)).isoformat())
    before = {
        "expires_at": (stamp + timedelta(days=1)).isoformat(),
        "application_ids": [app.id],
        "evidence_ids": ["a"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "old",
    }
    after = before | {"evidence_ids": ["a", "b"], "approval_reference": "explicit amendment"}
    with repo.db as db:
        db.execute(
            "UPDATE bridge_dispatches SET status='published',payload=? WHERE id=?",
            (json.dumps(old), old["id"]),
        )
        db.execute("INSERT INTO bridge_policies VALUES (1,?,0)", (json.dumps(before),))
        db.execute("INSERT INTO bridge_policies VALUES (2,?,1)", (json.dumps(after),))
    native = r.get_native(repo, app.id, 1)
    permit = {
        "request_id": item.request_id,
        "dispatch_id": old["id"],
        "previous_policy_id": 1,
        "policy_id": 2,
        "reservation_fingerprint": fingerprint(native),
    }
    verified = {
        "status": "unreviewed_reissue_verified",
        "permit": permit,
        "permit_fingerprint": fingerprint(permit),
    }
    q = SimpleNamespace(
        repo=repo,
        view=lambda a: {"application": a, "vacancy": job, "issues": []},
        candidates=SimpleNamespace(
            evidence=lambda ids: [e for e in evidence if e["id"] in ids], fingerprint=None
        ),
    )
    settings = SimpleNamespace(
        orchestration_directory=tmp_path,
        google_cv_document_id="master",
        bridge_folder_id="folder",
        timezone="Europe/London",
    )
    monkeypatch.setattr(r, "verify_source", lambda *a, **k: verified)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.latest_observation", lambda *a: {}
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.private_preparation.preparation_blocker", lambda *a: None
    )
    return SimpleNamespace(
        q=q, settings=settings, old=old, item=item, native=native, app=app, after=after
    )


def test_policy_reissue_archives_original_and_queues_new_request(reissue_case):
    x = reissue_case
    result = r.reissue_verified(x.q, x.settings, None, x.old["id"])
    assert result["status"] == "fresh_preparation_queued"
    assert r.request_status(x.q.repo, x.item.request_id) == "superseded"
    assert r.request_status(x.q.repo, result["request_id"]) == "pending"
    db = x.q.repo.db
    archived = db.execute("SELECT reservation FROM retired_native_reservations").fetchone()[0]
    assert json.loads(archived) == x.native
    assert db.execute("SELECT count(*) FROM orchestration_responses").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM application_native_cvs").fetchone()[0] == 0
    assert db.execute("SELECT status,payload FROM bridge_dispatches").fetchone() == (
        "superseded",
        json.dumps(x.old),
    )
    new = r.OrchestrationRequest.model_validate_json(
        db.execute(
            "SELECT payload FROM orchestration_requests WHERE request_id=?", (result["request_id"],)
        ).fetchone()[0]
    )
    assert [e["id"] for e in new.payload["preparation"]["evidence"]] == ["a", "b"]
    assert (x.settings.orchestration_directory / "outbox" / f"{new.request_id}.json").is_file()
    assert x.q.repo.get(x.app.id).approved_version is None
    with pytest.raises(QueueError):
        r.reissue_verified(x.q, x.settings, None, x.old["id"])


def test_policy_reissue_refuses_scope_changes_and_ambiguous_response(reissue_case):
    x = reissue_case
    db = x.q.repo.db
    with db:
        db.execute(
            "UPDATE bridge_policies SET payload=? WHERE id=2",
            (json.dumps(x.after | {"application_ids": [x.app.id, 99]}),),
        )
    with pytest.raises(QueueError, match="evidence-only"):
        r.reissue_verified(x.q, x.settings, None, x.old["id"])
    with db:
        db.execute("UPDATE bridge_policies SET payload=? WHERE id=2", (json.dumps(x.after),))
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            ("response", x.item.request_id, "blocked", "{}"),
        )
    with pytest.raises(QueueError):
        r.reissue_verified(x.q, x.settings, None, x.old["id"])
    assert db.execute("SELECT count(*) FROM retired_native_reservations").fetchone()[0] == 0
    assert r.get_native(x.q.repo, x.app.id, 1) == x.native


def test_repeated_interruption_uses_next_fence_without_reusing_expired_grant(expired):
    x = expired
    x.old["fence"] = 2
    with x.repo.db as db:
        db.execute(
            "UPDATE bridge_dispatches SET fence=2,payload=? WHERE id=?",
            (json.dumps(x.old), x.old["id"]),
        )
    new = r.reserve_reviewed_fence(x.repo, x.item, x.old, x.verified, 3, x.stamp)
    assert new["fence"] == 3
    assert new["claim_nonce"] is None
    assert new["id"] != x.old["id"]
