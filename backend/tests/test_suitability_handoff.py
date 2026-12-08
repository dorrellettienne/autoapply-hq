"""Exercise durable staging, continuation and restart without real employer writes."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from sqlite3 import connect
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services import suitability_handoff as h
from hiringcafe_autoapply.services.orchestration import read_json, safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    now = datetime.now(UTC)
    vacancy = {"description": "Technical support", "hiringcafe_url": "https://hiringcafe.com/job/x"}
    body = {
        "version": 1,
        "kind": "suitability",
        "application_id": 9,
        "hiringcafe_id": "fixture",
        "payload": {"vacancy": vacancy, "vacancy_fingerprint": fingerprint(vacancy)},
    }
    rid = fingerprint(body)
    did = "d" * 64
    request = OrchestrationRequest(
        **body, request_id=rid, request_fingerprint=rid, created_at=now - timedelta(minutes=1)
    )
    dispatch = {
        "id": did,
        "claim_nonce": None,
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "lease_expires_at": (now + timedelta(hours=1)).isoformat(),
    }
    context = {"context_fingerprint": "c" * 64, "vacancy_fingerprint": fingerprint(vacancy)}
    draft = {
        "context_fingerprint": context["context_fingerprint"],
        "score": 43,
        "skills_gaps": ["SQL"],
    }
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    with connect(":memory:") as db:
        db.execute("CREATE TABLE orchestration_responses(request_id, response_id, status)")
        queue = SimpleNamespace(repo=SimpleNamespace(db=db))
        state = {"status": "published", "published": [], "claims": 0, "received": 0}
        monkeypatch.setattr(h, "open_queue", lambda _: nullcontext(queue))
        monkeypatch.setattr(h, "latest", lambda *_: (request, dict(dispatch), state["status"]))
        monkeypatch.setattr(h, "assessment_context", lambda *_: dict(context))

        def status(repo, identifier):
            return (
                "completed"
                if repo.db.execute(
                    "SELECT 1 FROM orchestration_responses WHERE request_id=?", (identifier,)
                ).fetchone()
                else "pending"
            )

        monkeypatch.setattr(h, "request_status", status)

        def check_offer(*_, claim=False, suitability_only=False):
            assert suitability_only
            if claim:
                state["claims"] += 1
                dispatch["claim_nonce"] = "n" * 64
                state["status"] = "reserved"
            return {"kind": "suitability"}

        monkeypatch.setattr(h, "check_offer", check_offer)
        monkeypatch.setattr(
            h,
            "verify_grant",
            lambda *_: (
                {"status": "lease_verified", "dispatch": dict(dispatch)}
                if state["status"] == "published" and dispatch["claim_nonce"]
                else None
            ),
        )

        def publish(_, client, request_id, dispatch_id, nonce, raw):
            assert (request_id, dispatch_id, nonce) == (rid, did, dispatch["claim_nonce"])
            state["published"].append(raw)
            client.wrapper = {"dispatch": dict(dispatch), "response": raw}
            return {"status": "private_response_published_and_read_back", "row": 18}

        monkeypatch.setattr(h, "publish", publish)
        monkeypatch.setattr(h, "read_hosted_response", lambda _, client, values: client.wrapper)

        def receive(queue, _, client, wrapper):
            assert wrapper == client.wrapper
            response = wrapper["response"]
            queue.repo.db.execute(
                "INSERT INTO orchestration_responses VALUES (?,?,?)",
                (rid, response["response_id"], "completed"),
            )
            queue.repo.db.commit()
            state["received"] += 1

        monkeypatch.setattr(h, "receive", receive)
        client = SimpleNamespace(values=lambda *_: [[18]], wrapper=None)
        yield SimpleNamespace(
            settings=settings,
            client=client,
            queue=queue,
            request=request,
            dispatch=dispatch,
            draft=draft,
            context=context,
            state=state,
            rid=rid,
            did=did,
        )
    db.close()


def stage(s):
    return h.stage(s.settings, s.client, s.rid, s.did, s.draft)


def grant(s):
    s.state["status"] = "published"


def test_complete_durable_work_after_worker_exits(scenario):
    s = scenario
    assert stage(s)["status"] == "durable_assessment_staged"
    assert s.state["claims"] == 0
    assert h.begin(s.settings, s.client)["status"] == "claim_written"
    assert h.complete(s.queue, s.settings, s.client)["status"] == "awaiting_grant"
    grant(s)
    result = h.complete(s.queue, s.settings, s.client)
    assert result["status"] == "registered"
    assert s.state["claims"] == 1 and s.state["received"] == 1
    assert s.state["published"][0]["payload"]["score"] == 43
    assert h.begin(s.settings, s.client)["status"] == "no_handoff"
    assert h.complete(s.queue, s.settings, s.client)["status"] == "no_handoff"
    assert len(s.state["published"]) == 1


def test_stage_is_immutable_and_one_pending(scenario):
    s = scenario
    stage(s)
    assert stage(s)["status"] == "handoff_already_staged"
    with pytest.raises(QueueError, match="differs"):
        h.stage(s.settings, s.client, s.rid, s.did, s.draft | {"score": 99})
    with pytest.raises(QueueError, match="awaits reconciliation"):
        h.stage(s.settings, s.client, s.rid, "a" * 64, s.draft)
    assert s.state["claims"] == 0


def test_restart_reuses_identical_frozen_response(scenario, monkeypatch):
    s = scenario
    stage(s)
    h.begin(s.settings, s.client)
    grant(s)
    original = h.publish

    def interrupted(*args):
        original(*args)
        raise OSError("Interrupted after write")

    monkeypatch.setattr(h, "publish", interrupted)
    assert h.bounded(h.complete, s.queue, s.settings, s.client)["status"] == "blocked"
    frozen = read_json(h.folder(s.settings) / "sealed" / f"{s.did}.json")
    monkeypatch.setattr(h, "publish", original)
    assert h.complete(s.queue, s.settings, s.client)["status"] == "registered"
    assert s.state["published"] == [frozen, frozen]
    assert s.state["claims"] == 1 and s.state["received"] == 1


def test_resume_after_import_before_receipt(scenario, monkeypatch):
    s = scenario
    stage(s)
    h.begin(s.settings, s.client)
    grant(s)
    original = h.record

    def interrupted(settings, value, status, **fields):
        if status == "registered":
            raise OSError("Interrupted after import")
        return original(settings, value, status, **fields)

    monkeypatch.setattr(h, "record", interrupted)
    assert h.bounded(h.complete, s.queue, s.settings, s.client)["status"] == "blocked"
    monkeypatch.setattr(h, "record", original)
    assert h.complete(s.queue, s.settings, s.client)["status"] == "registered"
    assert s.state["received"] == 1 and len(s.state["published"]) == 1


def test_changed_evidence_and_expired_lease_block(scenario):
    s = scenario
    stage(s)
    h.begin(s.settings, s.client)
    grant(s)
    s.context["context_fingerprint"] = "e" * 64
    assert h.complete(s.queue, s.settings, s.client)["reason"] == "assessment_context_changed"
    assert not s.state["published"]


def test_expired_dispatch_never_claimed(scenario):
    s = scenario
    stage(s)
    s.dispatch["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert h.begin(s.settings, s.client)["reason"] == "offer_expired_or_changed"
    assert s.state["claims"] == 0


def test_wake_on_durable_stage(tmp_path, monkeypatch):
    from hiringcafe_autoapply.services import orchestration as o

    before = o.suitability_inbox_signature(tmp_path)

    def write(_):
        safe_write(tmp_path / "suitability-handoff" / "inbox" / "new.json", {"test": True})

    monkeypatch.setattr(o, "sleep", write)
    assert (
        o.wait_for_cycle(
            tmp_path, tmp_path / "stop.request", 30, o.recruitment_inbox_signature(tmp_path), before
        )
        == "suitability_handoff_changed"
    )


@pytest.mark.parametrize("reserved", [False, True])
def test_targeted_runner_advances_only_exact_handoff(scenario, monkeypatch, reserved):
    from hiringcafe_autoapply.integrations import google_bridge
    from hiringcafe_autoapply.services import (
        bridge,
        cv_handoff,
        cv_recovery,
        local_hq,
        worker_claim,
    )
    from hiringcafe_autoapply.services import orchestration as o

    s = scenario
    stage(s)
    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    monkeypatch.setattr(cv_handoff, "current", lambda _: None)
    monkeypatch.setattr(google_bridge, "connect_bridge", lambda _: nullcontext(s.client))
    def worker_queue(_, *, vacancy_writes=False):
        assert vacancy_writes
        return nullcontext(s.queue)

    monkeypatch.setattr(local_hq, "writable_queue", worker_queue)
    monkeypatch.setattr(o, "request_status", h.request_status)
    monkeypatch.setattr(worker_claim, "latest", h.latest)
    calls = []

    def grant_claim(*args):
        calls.append("grant")
        if reserved:
            return False
        s.dispatch["claim_nonce"] = "n" * 64
        s.state["status"] = "reserved"
        return True

    def publish_grant(*args, **kwargs):
        calls.append("publish")
        grant(s)

    monkeypatch.setattr(bridge, "grant_hourly_claim", grant_claim)
    monkeypatch.setattr(bridge, "publish", publish_grant)
    if reserved:
        s.dispatch["claim_nonce"] = "n" * 64
        s.state["status"] = "reserved"
    result = o.advance_suitability_handoff(s.settings)
    assert result["status"] == "registered"
    assert calls == ["grant", "publish"]
    assert s.state["received"] == 1
    assert len(s.state["published"]) == 1


def test_targeted_assessment_defers_to_active_cv(scenario, monkeypatch):
    from hiringcafe_autoapply.services import cv_handoff, cv_recovery
    from hiringcafe_autoapply.services import orchestration as o

    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    monkeypatch.setattr(cv_handoff, "current", lambda _: {"status": "capture_ready"})
    assert o.advance_suitability_handoff(scenario.settings)["status"] == "deferred_for_active_cv"
    assert scenario.state["claims"] == 0


@pytest.mark.parametrize("tampered", [False, True])
def test_completed_bridge_replay_uses_exact_local_evidence(scenario, monkeypatch, tampered):
    import json

    from hiringcafe_autoapply.services import bridge

    s = scenario
    raw = h.seal(s.request, s.context, s.draft, datetime.now(UTC))
    dispatch = dict(s.dispatch, id=s.did, worker="hosted-chatgpt", fence=1)
    wrapper = {"response": raw, "dispatch": dispatch}
    db = s.queue.repo.db
    db.execute("ALTER TABLE orchestration_responses ADD COLUMN payload")
    db.execute("CREATE TABLE bridge_dispatches(id,request_id,status,payload)")
    db.execute("CREATE TABLE bridge_operations(operation_key,file_id)")
    db.execute(
        "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
        (raw["request_id"], raw["response_id"], "completed", json.dumps(raw)),
    )
    db.execute(
        "INSERT INTO bridge_dispatches VALUES (?,?,?,?)",
        (s.did, s.rid, "completed", json.dumps(dispatch)),
    )
    db.execute(
        "INSERT INTO bridge_operations VALUES (?,?)",
        (fingerprint(["response-slot", s.did]), "slot"),
    )
    cells = dict(
        schema_version=1,
        response_id=raw["response_id"],
        request_id=s.rid,
        request_fingerprint=s.request.request_fingerprint,
        response_kind=raw["kind"],
        published_at=raw["published_at"],
        payload_fingerprint=fingerprint(wrapper),
        processing_status=raw["status"],
        error_code="",
        payload_document_url="https://docs.google.com/document/d/slot/edit",
        dispatch_id=s.did,
        worker="hosted-chatgpt",
        fence=1,
    )
    if tampered:
        cells["payload_fingerprint"] = "bad"
    values = [cells[key] for key in bridge.RESPONSE_COLUMNS]
    client = SimpleNamespace(
        check=lambda: None, check_header=lambda *args: None, values=lambda *args: [values]
    )

    def forbid_download(*args):
        pytest.fail("Completed unchanged response must not download documents")

    monkeypatch.setattr(bridge, "read_hosted_response", forbid_download)
    result = bridge.pull(s.queue, s.settings, client)
    assert result[0]["status"] == ("rejected" if tampered else "replay")
