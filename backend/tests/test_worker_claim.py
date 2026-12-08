"""The worker must verify the exact private offer before writing its claim."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services.bridge import REQUEST_TAB, RESPONSE_TAB
from hiringcafe_autoapply.services.worker_claim import doc_url, verify_offer
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def setup_offer(monkeypatch):
    t = datetime.now(UTC)
    body = {
        "version": 1,
        "kind": "suitability",
        "application_id": 1,
        "hiringcafe_id": "fixture",
        "payload": {},
    }
    digest = fingerprint(body)
    request = OrchestrationRequest(
        **body, request_id=digest, request_fingerprint=digest, created_at=t
    )
    dispatch = {
        "id": "dispatch",
        "row": 2,
        "fence": 1,
        "expires_at": (t + timedelta(hours=1)).isoformat(),
    }
    payload = {
        "request": request.model_dump(mode="json"),
        "dispatch": dispatch,
        "response_document_url": doc_url("response"),
    }
    row = [
        1,
        digest,
        digest,
        "suitability",
        1,
        "fixture",
        t.isoformat(),
        doc_url("payload"),
        fingerprint(payload),
        "queued",
        "dispatch",
        "hosted-chatgpt",
        1,
        "",
        dispatch["expires_at"],
    ]
    files = {
        fingerprint(["payload", "dispatch"]): "payload",
        fingerprint(["response-slot", "dispatch"]): "response",
    }
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_claim.reserved_file", lambda repo, key: files[key]
    )

    class Client:
        forbidden = {"master"}
        response = ""
        response_rows = []

        def check(self):
            pass

        def check_header(self, tab, header):
            pass

        def private(self, identifier, mime, *, in_folder):
            assert identifier in {"payload", "response"} and in_folder

        def text(self, identifier):
            return json.dumps(payload) if identifier == "payload" else self.response

        def values(self, tab, span):
            if tab == REQUEST_TAB:
                assert span == "A2:O2"
                return [row]
            assert tab == RESPONSE_TAB
            return self.response_rows

    return SimpleNamespace(repo=None), request, dispatch, Client(), row, payload


def test_exact_offer_verified(setup_offer):
    queue, request, dispatch, client, *_ = setup_offer
    result = verify_offer(queue, None, client, request, dispatch)
    assert result["dispatch_id"] == "dispatch"
    assert result["response_file_id"] == "response"


def test_changed_workbook_row_refused(setup_offer):
    queue, request, dispatch, client, row, _ = setup_offer
    row[12] = 2
    with pytest.raises(QueueError, match="workbook row"):
        verify_offer(queue, None, client, request, dispatch)


def test_nonempty_response_and_existing_receipt_refused(setup_offer):
    queue, request, dispatch, client, *_ = setup_offer
    client.response = "prior claim"
    with pytest.raises(QueueError, match="not empty"):
        verify_offer(queue, None, client, request, dispatch)
    client.response = ""
    client.response_rows = [[""] * 10 + ["dispatch"]]
    with pytest.raises(QueueError, match="response row already"):
        verify_offer(queue, None, client, request, dispatch)


def test_changed_payload_refused(setup_offer):
    queue, request, dispatch, client, _, payload = setup_offer
    payload["response_document_url"] = doc_url("master")
    with pytest.raises(QueueError, match="disagrees"):
        verify_offer(queue, None, client, request, dispatch)


def test_capability_filter_preserves_priority_and_never_adds_offers():
    from hiringcafe_autoapply.services.worker_claim import eligible_for_capabilities

    offers = [
        {"kind": "preparation", "request_id": "a"},
        {"kind": "screening", "request_id": "b"},
        {"kind": "suitability", "request_id": "c"},
        {"kind": "suitability", "request_id": "d"},
    ]
    assert eligible_for_capabilities(offers) == offers
    assert eligible_for_capabilities(offers, True) == offers[2:]
    assert eligible_for_capabilities(offers[:2], True) == []


def test_capability_filtered_claim_cannot_target_screening(monkeypatch, setup_offer):
    from contextlib import nullcontext

    from hiringcafe_autoapply.services import worker_claim

    queue, request, dispatch, client, *_ = setup_offer
    offers = [
        {"kind": "screening", "request_id": "screen", "dispatch_id": "screen-dispatch"},
        {"kind": "suitability", "request_id": request.request_id, "dispatch_id": dispatch["id"]},
    ]
    monkeypatch.setattr(worker_claim, "open_queue", lambda _: nullcontext(queue))
    monkeypatch.setattr(worker_claim, "select_offers", lambda *args: {"offers": offers})
    monkeypatch.setattr(worker_claim, "latest", lambda *args: (request, dispatch, "published"))
    monkeypatch.setattr(worker_claim, "eligibility", lambda *args: None)
    with pytest.raises(QueueError, match="Highest-priority"):
        worker_claim.check_offer(
            None, client, "screen", "screen-dispatch", claim=True, suitability_only=True
        )
    result = worker_claim.check_offer(None, client, suitability_only=True)
    assert result["request_id"] == request.request_id
    assert result["kind"] == "suitability"
    assert result["status"] == "offer_verified_not_claimed"
    assert client.response == ""


def test_durable_continuation_selects_only_exact_eligible_cv(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from hiringcafe_autoapply.services import worker_claim as w

    offers = [
        {"kind": "preparation", "request_id": "new", "dispatch_id": "new-dispatch"},
        {"kind": "preparation", "request_id": "old", "dispatch_id": "old-dispatch"},
        {"kind": "screening", "request_id": "screen", "dispatch_id": "screen-dispatch"},
    ]
    q = SimpleNamespace()
    monkeypatch.setattr(w, "open_queue", lambda _: nullcontext(q))
    monkeypatch.setattr(w, "select_offers", lambda *a: {"offers": offers})
    monkeypatch.setattr(
        w, "latest", lambda q, rid: (SimpleNamespace(request_id=rid), {}, "published")
    )
    monkeypatch.setattr(w, "eligibility", lambda *a: None)
    monkeypatch.setattr(w, "verify_offer", lambda q, s, c, r, d: {"request_id": r.request_id})
    with pytest.raises(QueueError, match="Highest-priority"):
        w.check_offer(None, None, "old", "old-dispatch")
    assert w.check_offer(None, None, "old", "old-dispatch", durable_cv=True)["request_id"] == "old"
    with pytest.raises(QueueError, match="no longer eligible"):
        w.check_offer(None, None, "screen", "screen-dispatch", durable_cv=True)
    with pytest.raises(QueueError, match="no longer eligible"):
        w.check_offer(None, None, "old", "different-dispatch", durable_cv=True)
