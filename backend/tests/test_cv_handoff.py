"""Durable CV handoff contract with isolated runner/hosted worker boundaries."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services import cv_handoff as h
from hiringcafe_autoapply.services.cv_template_fixture import BULLETS, ORIGINAL, REPO
from hiringcafe_autoapply.services.orchestration import read_json, safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError

real_highest = h.highest


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    rid, did = "a" * 64, "b" * 64
    now = datetime.now(UTC)
    offer = {"request_id": rid, "dispatch_id": did, "kind": "preparation"}
    rows = [
        {
            "text": t,
            "bullet": i in BULLETS,
            "links": [{"label": "GitHub Project Link", "locator": REPO}] if i == 17 else [],
        }
        for i, t in enumerate(ORIGINAL)
    ]
    ctx = {
        "offer": offer,
        "copy_revision": "revision-1",
        "copy_rows": rows,
        "original_text": "Python and Git.",
        "preparation": {
            "vacancy": {"description": "Python and Git support"},
            "evidence": [{"id": "fixture"}],
        },
        "native_plan": {},
    }
    dispatch = {
        "id": did,
        "claim_nonce": None,
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "lease_expires_at": (now + timedelta(hours=1)).isoformat(),
    }
    draft = {
        "context_fingerprint": h.context_digest(ctx),
        "plan": {
            "copy_revision": "revision-1",
            "edits": [
                {"index": 1, "text": "Synthetic Support Engineer", "evidence_ids": ["fixture"]},
                {"index": 4, "text": "Synthetic tailored summary.", "evidence_ids": ["fixture"]},
            ],
        },
        "initial_structure_result": {"score": 70, "grade": "Good", "checks": [], "top_fixes": []},
        "initial_assessed_at": now.isoformat(),
        "keyword_terms": ["Python", "Git"],
    }
    state = {
        "request": "pending",
        "dispatch": "published",
        "claims": 0,
        "edits": 0,
        "captures": 0,
        "publications": 0,
    }
    q = SimpleNamespace(repo=SimpleNamespace())
    client = SimpleNamespace()
    monkeypatch.setattr(h, "highest", lambda _: offer)
    monkeypatch.setattr(h, "context", lambda *_, **__: ctx)
    monkeypatch.setattr(h, "open_queue", lambda _: nullcontext(q))
    monkeypatch.setattr(h, "request_status", lambda *_: state["request"])
    monkeypatch.setattr(h, "latest", lambda *_: (None, dict(dispatch), state["dispatch"]))

    def claim(*_, claim=False, durable_cv=False):
        assert claim and durable_cv
        state["claims"] += 1
        dispatch["claim_nonce"] = "c" * 64
        state["dispatch"] = "reserved"

    monkeypatch.setattr(h, "check_offer", claim)
    monkeypatch.setattr(
        h,
        "verify_grant",
        lambda *_: (
            {"status": "lease_verified", "dispatch": dispatch}
            if dispatch["claim_nonce"] and state["dispatch"] == "published"
            else None
        ),
    )

    def apply(*args):
        assert args[-1] == draft["plan"]
        state["edits"] += 1
        return {"revision": "revision-2"}

    monkeypatch.setattr(h, "apply", apply)

    def capture(*args):
        state["captures"] += 1
        receipt = {"document_revision": "revision-2", "files": {}}
        root = settings.orchestration_directory / "worker-captures" / did
        safe_write(root / "receipt.json", receipt)
        return receipt

    monkeypatch.setattr(h, "capture", capture)
    monkeypatch.setattr(h, "signal_bridge", lambda *_: None)
    cached = {
        "context": ctx,
        "context_fingerprint": h.context_digest(ctx),
        "checked_at": (now - timedelta(seconds=1)).isoformat(),
    }
    safe_write(h.path(settings, did, "contexts"), cached)
    return SimpleNamespace(
        s=settings,
        c=client,
        q=q,
        ctx=ctx,
        cached=cached,
        rid=rid,
        did=did,
        dispatch=dispatch,
        draft=draft,
        state=state,
    )


def test_initial_handoff_stays_durable_and_only_runner_claims(scenario):
    x = scenario
    assert h.stage_plan(x.s, x.did, x.draft)["status"] == "durable_cv_plan_staged"
    assert h.stage_plan(x.s, x.did, x.draft)["status"] == "cv_plan_already_staged"
    assert x.state["claims"] == 0
    assert h.begin(x.s, x.c)["status"] == "claim_written"
    assert h.complete(x.q, x.s, x.c)["status"] == "awaiting_cv_grant"
    x.state["dispatch"] = "published"
    result = h.complete(x.q, x.s, x.c)
    assert result["status"] == "capture_ready"
    assert h.complete(x.q, x.s, x.c) == result
    assert x.state["edits"] == x.state["captures"] == x.state["claims"] == 1
    assert h.status_report(x.s)["captured_text_path"].endswith("cv.txt")
    assert not h.path(x.s, x.did, "reviews").exists()


def test_plan_validation_accepts_keyword_from_exact_vacancy_title(scenario):
    x = scenario
    x.ctx["preparation"]["vacancy"]["title"] = "ITS Support Engineer"
    x.cached["context_fingerprint"] = h.context_digest(x.ctx)
    safe_write(h.path(x.s, x.did, "contexts"), x.cached)
    draft = x.draft | {
        "context_fingerprint": x.cached["context_fingerprint"],
        "keyword_terms": ["ITS Support Engineer", "Python"],
        "initial_assessed_at": datetime.now(UTC).isoformat(),
    }

    assert h.stage_plan(x.s, x.did, draft)["status"] == "durable_cv_plan_staged"


def test_reject_conflicting_plan_stale_context_and_expiry(scenario):
    x = scenario
    with pytest.raises(QueueError, match="different verified context"):
        h.stage_plan(x.s, x.did, x.draft | {"context_fingerprint": "e" * 64})
    h.stage_plan(x.s, x.did, x.draft)
    with pytest.raises(QueueError, match="differs"):
        h.stage_plan(x.s, x.did, x.draft | {"keyword_terms": ["Git"]})
    x.dispatch["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert h.begin(x.s, x.c)["status"] == "review_required"
    assert x.state["claims"] == 0


def test_fresh_context_change_blocks_claim(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["copy_revision"] = "changed"
    assert h.begin(x.s, x.c)["reason"] == "cv_context_changed"
    assert x.state["claims"] == 0


def test_expired_grant_does_not_edit(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    h.begin(x.s, x.c)
    x.state["dispatch"] = "published"
    x.dispatch["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert h.complete(x.q, x.s, x.c)["reason"] == "lease_expired"
    assert x.state["edits"] == 0


@pytest.mark.parametrize("error", [OSError, QueueError])
def test_capture_restart_reuses_edit_receipt(scenario, monkeypatch, error):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    h.begin(x.s, x.c)
    x.state["dispatch"] = "published"
    capture = h.capture

    def interrupted(*_):
        raise error("synthetic interrupted capture")

    monkeypatch.setattr(h, "capture", interrupted)
    assert h.bounded(h.complete, x.q, x.s, x.c)["status"] == "blocked"
    assert read_json(h.path(x.s, x.did, "edits"))["revision"] == "revision-2"
    assert h.status_report(x.s)["status"] == "export_failed"
    monkeypatch.setattr(h, "capture", capture)
    assert h.complete(x.q, x.s, x.c)["status"] == "capture_ready"
    assert x.state["edits"] == 1


def test_final_review_requires_exact_initial_receipt_and_active_lease(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    with pytest.raises(QueueError, match="not ready"):
        h.stage_review(x.s, x.did, {})
    h.begin(x.s, x.c)
    x.state["dispatch"] = "published"
    h.complete(x.q, x.s, x.c)
    draft = {
        "initial_structure_result": {"score": 99},
        "final_assessed_at": datetime.now(UTC).isoformat(),
    }
    with pytest.raises(QueueError, match="changed initial ATS"):
        h.stage_review(x.s, x.did, draft)
    x.dispatch["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with pytest.raises(QueueError, match="lease"):
        h.stage_review(x.s, x.did, draft)


def test_staged_cv_keeps_exact_dispatch_when_priority_changes(scenario, monkeypatch):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    monkeypatch.setattr(h, "highest", lambda _: {"dispatch_id": "d" * 64, "kind": "preparation"})

    def exact(settings, client, rid, did, *, durable_cv=False):
        assert (rid, did) == (x.rid, x.did) and durable_cv
        return x.ctx

    monkeypatch.setattr(h, "context", exact)
    assert h.begin(x.s, x.c)["status"] == "claim_written"
    assert x.state["claims"] == 1


def test_retry_preclaim_preserves_failed_receipt_and_refuses_changed_context(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["copy_revision"] = "changed"
    failed = h.begin(x.s, x.c)
    assert failed["reason"] == "cv_context_changed"
    with pytest.raises(QueueError, match="genuinely changed"):
        h.retry_preclaim(x.s, x.c, x.did)
    x.ctx["copy_revision"] = "revision-1"
    assert h.retry_preclaim(x.s, x.c, x.did)["status"] == "plan_staged"
    assert read_json(h.path(x.s, x.did, "preclaim-retries")) == failed
    assert x.state["claims"] == 0
    assert h.begin(x.s, x.c)["status"] == "claim_written"


def test_revision_replan_archives_old_work_and_requires_fresh_ai(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["copy_revision"] = "new-revision"
    failed = h.begin(x.s, x.c)
    assert h.replan_preclaim(x.s, x.c, x.did)["status"] == "awaiting_plan"
    archive = read_json(h.path(x.s, x.did, "preclaim-replans"))
    assert archive["receipt"] == failed and archive["plan"] == x.draft
    assert archive["context"]["context"]["copy_revision"] == "revision-1"
    assert h.current(x.s) is None
    assert x.state["claims"] == x.state["edits"] == 0
    with pytest.raises(QueueError, match="different verified context"):
        h.stage_plan(x.s, x.did, x.draft)
    cached = h.load_context(x.s, x.did)
    draft = x.draft | {
        "context_fingerprint": cached["context_fingerprint"],
        "plan": x.draft["plan"] | {"copy_revision": "new-revision"},
        "initial_assessed_at": datetime.now(UTC).isoformat(),
    }
    assert h.stage_plan(x.s, x.did, draft)["status"] == "durable_cv_plan_staged"
    assert h.begin(x.s, x.c)["status"] == "claim_written"


def test_replan_rejects_substantive_change_and_existing_side_effects(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["original_text"] = "Changed source"
    h.begin(x.s, x.c)
    with pytest.raises(QueueError, match="Substantive"):
        h.replan_preclaim(x.s, x.c, x.did)
    assert h.path(x.s, x.did, "plans").exists()
    safe_write(h.path(x.s, x.did, "edits"), {"revision": "edited"})
    with pytest.raises(QueueError, match="side effects"):
        h.replan_preclaim(x.s, x.c, x.did)
    assert x.state["claims"] == 0


def test_runner_recovers_revision_failure_without_nested_lock(scenario):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["copy_revision"] = "new-revision"
    h.begin(x.s, x.c)
    assert h.complete(x.q, x.s, x.c)["status"] == "cv_context_cached"
    assert read_json(h.path(x.s, x.did, "receipts"))["status"] == "awaiting_plan"
    assert not h.path(x.s, x.did, "plans").exists()


def test_replan_recovers_interruption_after_archiving(scenario, monkeypatch):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    x.ctx["copy_revision"] = "new-revision"
    h.begin(x.s, x.c)
    cache = h.cache_context

    def interrupted(*_):
        raise OSError("interrupted")

    monkeypatch.setattr(h, "cache_context", interrupted)
    with pytest.raises(OSError):
        h.replan_preclaim(x.s, x.c, x.did)
    assert h.path(x.s, x.did, "preclaim-replans").exists()
    monkeypatch.setattr(h, "cache_context", cache)
    assert h.replan_preclaim(x.s, x.c, x.did)["status"] == "awaiting_plan"


def test_only_fresh_durable_cv_qualifies_for_next_hour_review_window(scenario):
    from hiringcafe_autoapply.services.bridge import initial_processing_minutes

    x = scenario
    x.ctx["policy_id"] = 10
    cached = x.cached | {"context": x.ctx, "context_fingerprint": h.context_digest(x.ctx)}
    safe_write(h.path(x.s, x.did, "contexts"), cached)
    draft = x.draft | {"context_fingerprint": cached["context_fingerprint"]}
    h.stage_plan(x.s, x.did, draft)
    req = SimpleNamespace(
        kind="preparation", request_id=x.rid, payload={"preparation": x.ctx["preparation"]}
    )
    disp = x.dispatch | {"worker": "hosted-chatgpt", "version": 2, "fence": 1, "policy_id": 10}
    assert initial_processing_minutes(x.s, req, disp) == 90
    assert initial_processing_minutes(x.s, req, disp | {"claim_nonce": "c" * 64}) == 30
    assert initial_processing_minutes(x.s, req, disp | {"fence": 2}) == 30
    with pytest.raises(QueueError, match="context changed"):
        initial_processing_minutes(x.s, req, disp | {"policy_id": 11})


def test_targeted_cv_wake_preserves_unrelated_work_and_recovery(scenario, monkeypatch):
    from hiringcafe_autoapply.services import cv_recovery
    from hiringcafe_autoapply.services import orchestration as o

    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    before = o.bridge_wake_signature(x.s.orchestration_directory)
    assert o.cv_handoff_wake(x.s, before) is None
    assert o.cv_handoff_wake(x.s, None) is None
    wake = x.s.orchestration_directory / "worker-bridge-wake"
    safe_write(wake / f"{x.did}-claim.json", {"request_id": x.rid})
    assert o.cv_handoff_wake(x.s, before) == x.did
    before = o.bridge_wake_signature(x.s.orchestration_directory)
    safe_write(wake / f"{x.did}-response.json", {"request_id": x.rid})
    assert o.cv_handoff_wake(x.s, before) == x.did
    monkeypatch.setattr(cv_recovery, "active", lambda _: "recovery")
    assert o.cv_handoff_wake(x.s, before) is None
    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    safe_write(wake / "candidate-action-1.json", {"application_id": 1})
    assert o.cv_handoff_wake(x.s, before) is None
    before = o.bridge_wake_signature(x.s.orchestration_directory)
    safe_write(wake / f"{'c' * 64}-claim.json", {"request_id": "c" * 64})
    assert o.cv_handoff_wake(x.s, before) is None

    def unreadable(_):
        raise OSError("Synthetic transient read error")

    monkeypatch.setattr(h, "current", unreadable)
    assert o.cv_handoff_wake(x.s, before) is None


@pytest.mark.parametrize("granted", [False, True])
def test_targeted_cv_advances_exact_dispatch_without_broad_grant_scan(
    scenario, monkeypatch, granted
):
    from hiringcafe_autoapply.integrations import google_bridge
    from hiringcafe_autoapply.services import bridge, cv_recovery, local_hq, worker_claim
    from hiringcafe_autoapply.services import orchestration as o

    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    monkeypatch.setattr(google_bridge, "connect_bridge", lambda _: nullcontext(x.c))
    monkeypatch.setattr(local_hq, "writable_queue", lambda _: nullcontext(x.q))
    monkeypatch.setattr(o, "request_status", h.request_status)
    request = SimpleNamespace(kind="preparation", request_id=x.rid)
    monkeypatch.setattr(
        worker_claim, "latest", lambda *_: (request, dict(x.dispatch), x.state["dispatch"])
    )
    monkeypatch.setattr(h, "check_offer", lambda *_, **__: None)
    calls = []

    def grant(*args):
        assert args[3].request_id == x.rid and args[5]["id"] == x.did
        calls.append("grant")
        if granted:
            x.dispatch["claim_nonce"] = "c" * 64
            x.state["dispatch"] = "reserved"
        return granted

    def publish(*args, **kwargs):
        assert args[3].request_id == x.rid and kwargs == {"hourly": True}
        calls.append("publish")
        x.state["dispatch"] = "published"

    monkeypatch.setattr(bridge, "grant_hourly_claim", grant)
    monkeypatch.setattr(bridge, "publish", publish)
    monkeypatch.setattr(bridge, "sync_bridge", lambda *_, **__: pytest.fail("Broad grant scan"))
    result = o.advance_cv_handoff(x.s, x.did)
    assert result["status"] == ("capture_ready" if granted else "awaiting_cv_grant")
    assert x.state["edits"] == x.state["captures"] == int(granted)
    assert calls == (["grant", "publish"] if granted else ["grant"])


def test_targeted_cv_registration_uses_existing_importer(scenario, monkeypatch):
    from hiringcafe_autoapply.integrations import google_bridge
    from hiringcafe_autoapply.services import bridge, cv_recovery, local_hq, worker_claim
    from hiringcafe_autoapply.services import orchestration as o

    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    monkeypatch.setattr(cv_recovery, "active", lambda _: False)
    monkeypatch.setattr(google_bridge, "connect_bridge", lambda _: nullcontext(x.c))
    monkeypatch.setattr(local_hq, "writable_queue", lambda _: nullcontext(x.q))
    monkeypatch.setattr(o, "request_status", h.request_status)
    x.dispatch["claim_nonce"] = "c" * 64
    request = SimpleNamespace(kind="preparation", request_id=x.rid)
    monkeypatch.setattr(worker_claim, "latest", lambda *_: (request, dict(x.dispatch), "published"))
    calls = []

    def complete(*_):
        calls.append("complete")
        return {"status": "registered" if "import" in calls else "published"}

    monkeypatch.setattr(h, "complete", complete)
    monkeypatch.setattr(bridge, "pull", lambda *_, **__: calls.append("import"))

    def assess(settings, queue, request_id):
        assert settings is x.s and queue is x.q and request_id == x.rid
        assert calls == ["complete", "import", "complete"]
        calls.append("quality")
        return "needs_review"

    monkeypatch.setattr(o, "assess_registered_cv", assess)
    result = o.advance_cv_handoff(x.s, x.did)
    assert result == {"status": "registered", "quality": "needs_review"}
    assert calls == ["complete", "import", "complete", "quality"]


def test_concurrent_cv_capacity_exact_dispatch_and_resume(scenario, monkeypatch):
    x = scenario
    offers, drafts, contexts, dispatches = [], {}, {}, {}
    now = datetime.now(UTC)
    for index, letter in enumerate("bcdef"):
        did = letter * 64
        rid = str(index + 1) * 64
        # The fifth offer is for the first application, and must not be admitted.
        offer = {"application_id": index + 1 if index < 4 else 1,
                 "dispatch_id": did, "request_id": rid, "kind": "preparation"}
        ctx = deepcopy(x.ctx)
        ctx["offer"] = offer
        ctx["copy_revision"] = f"original-{letter}"
        h.cache_context(x.s, did, ctx)
        draft = deepcopy(x.draft)
        draft["context_fingerprint"] = h.context_digest(ctx)
        draft["plan"]["copy_revision"] = ctx["copy_revision"]
        draft["initial_assessed_at"] = datetime.now(UTC).isoformat()
        offers.append(offer)
        drafts[did] = draft
        contexts[did] = ctx
        dispatches[rid] = dict(
            x.dispatch, id=did,
            claim_nonce=None,
            expires_at=(now + timedelta(hours=1)).isoformat(),
            lease_expires_at=(now + timedelta(hours=1)).isoformat(),
        )
    # Put the duplicate application directly behind the first so it must be skipped.
    offers = [offers[0], offers[-1], *offers[1:-1]]
    first, duplicate, second, third, fourth = offers
    monkeypatch.setattr(h, "highest", real_highest)
    monkeypatch.setattr(h, "select_offers", lambda *_: {
        "offers": [item for item in offers if not dispatches[item["request_id"]]["claim_nonce"]]
    })
    monkeypatch.setattr(h, "latest", lambda _, rid: (None, dispatches[rid], "published"))
    monkeypatch.setattr(h, "context", lambda _, __, rid, did, **kw: contexts[did])
    claims, edits, captures = [], [], []

    def claim(_, __, rid, did, **kw):
        claims.append(did)
        dispatches[rid]["claim_nonce"] = "a" * 64

    def apply(_, __, rid, did, nonce, plan):
        assert dispatches[rid]["id"] == did and plan == drafts[did]["plan"]
        edits.append(did)
        return {"revision": f"edited-{did[0]}"}

    def capture(settings, client, rid, did, revision):
        assert dispatches[rid]["id"] == did
        captures.append(did)
        receipt = {"document_revision": revision, "files": {}}
        safe_write(settings.orchestration_directory / "worker-captures" / did / "receipt.json",
                   receipt)
        return receipt

    monkeypatch.setattr(h, "check_offer", claim)
    monkeypatch.setattr(h, "verify_grant", lambda *args: {"status": "lease_verified"})
    monkeypatch.setattr(h, "apply", apply)
    monkeypatch.setattr(h, "capture", capture)
    a, b, c = (item["dispatch_id"] for item in (first, second, third))
    assert h.stage_plan(x.s, a, drafts[a])["status"] == "durable_cv_plan_staged"
    assert h.highest(x.s) == second
    with pytest.raises(QueueError, match="already has an active CV"):
        h.stage_plan(x.s, duplicate["dispatch_id"], drafts[duplicate["dispatch_id"]])
    h.begin(x.s, x.c, a)
    assert h.complete(x.q, x.s, x.c, a)["status"] == "capture_ready"
    # A remains waiting for real AI review. B and C can independently claim/capture.
    assert h.status_report(x.s)["next_context"]["dispatch_id"] == b
    for did in (b, c):
        assert h.stage_plan(x.s, did, drafts[did])["status"] == "durable_cv_plan_staged"
        h.begin(x.s, x.c, did)
        assert h.complete(x.q, x.s, x.c, did)["dispatch_id"] == did
    assert h.active_dispatches(x.s) == [a, b, c]
    assert len(h.status_report(x.s)["active_dispatches"]) == 3
    assert h.status_report(x.s)["next_context"] is None
    with pytest.raises(QueueError, match="capacity reached"):
        h.stage_plan(x.s, fourth["dispatch_id"], drafts[fourth["dispatch_id"]])
    # Recreate process-local settings and resume each exact checkpoint without duplicate edits.
    restarted = SimpleNamespace(orchestration_directory=x.s.orchestration_directory)
    for did in (c, a, b):
        assert h.status_report(restarted, did)["status"] == "capture_ready"
        assert h.complete(x.q, restarted, x.c, did)["status"] == "capture_ready"
    assert claims == edits == captures == [a, b, c]
    assert h.stage_plan(restarted, a, drafts[a])["status"] == "cv_plan_already_staged"


def test_batched_cv_wakes_route_every_exact_handoff(scenario, monkeypatch):
    from hiringcafe_autoapply.services import orchestration as o

    x = scenario
    first, second = x.did, "d" * 64
    safe_write(h.path(x.s, first, "plans"), x.draft)
    safe_write(h.path(x.s, second, "plans"), x.draft)
    calls = []
    monkeypatch.setattr(
        o, "advance_cv_handoff",
        lambda settings, did: calls.append(did) or {"status": "capture_ready"},
    )
    signals = [
        {"request_id": "a" * 64, "dispatch_id": first, "kind": "claim"},
        {"request_id": "c" * 64, "dispatch_id": second, "kind": "response"},
        {"request_id": "a" * 64, "dispatch_id": first, "kind": "response"},
    ]
    result = o.advance_worker_signals(x.s, signals)
    assert result["status"] == "worker_signals_processed"
    assert calls == [first, second]
    assert [row["dispatch_id"] for row in result["results"]] == calls


@pytest.mark.parametrize("second_drift", [False, True])
def test_revision_drift_requires_fresh_capture_and_review(scenario, monkeypatch, second_drift):
    x = scenario
    h.stage_plan(x.s, x.did, x.draft)
    h.begin(x.s, x.c)
    x.state["dispatch"] = "published"
    first = h.complete(x.q, x.s, x.c)
    review = h.path(x.s, x.did, "reviews")
    safe_write(review, {"first": True})
    original_capture = x.s.orchestration_directory / "worker-captures" / x.did
    rechecks = []

    def retry(*args, recheck):
        assert args == (x.s, x.c, x.rid, x.did, None) and recheck
        fresh = {"document_revision": "revision-3"}
        safe_write(original_capture / "revision-recheck" / "receipt.json", fresh)
        rechecks.append(fresh)
        return fresh

    def seal(*args, recheck=False):
        assert args[-1] == ({"second": True} if recheck else {"first": True})
        if not recheck or second_drift:
            raise h.NativeRevisionChanged("different native revision")
        return {"response_id": "refreshed"}

    def publish(*args):
        assert not second_drift and args[-1] == {"response_id": "refreshed"}
        x.state["publications"] += 1
        return {"status": "private_response_published_and_read_back", "row": 42}

    monkeypatch.setattr(h, "capture", retry)
    monkeypatch.setattr(h, "seal_completed", seal)
    monkeypatch.setattr(h, "publish", publish)

    second = h.complete(x.q, x.s, x.c)
    assert second["status"] == "capture_ready"
    assert second["revision"] == "revision-3"
    assert second["lease_expires_at"] == first["lease_expires_at"]
    status = h.dispatch_status(x.s, x.did)
    assert not status["review_staged"]
    assert "revision-recheck" in status["captured_text_path"]
    assert read_json(review) == {"first": True}
    assert h.complete(x.q, x.s, x.c) == second

    safe_write(h.path(x.s, x.did, "revision-reviews"), {"second": True})
    result = h.complete(x.q, x.s, x.c)
    if second_drift:
        assert result["reason"] == "native_revision_changed"
        assert x.state["publications"] == 0
    else:
        assert result["response_id"] == "refreshed"
        assert h.complete(x.q, x.s, x.c)["status"] == "awaiting_cv_registration"
        assert x.state["publications"] == 1
    assert len(rechecks) == 1
    assert x.state["edits"] == x.state["claims"] == 1
