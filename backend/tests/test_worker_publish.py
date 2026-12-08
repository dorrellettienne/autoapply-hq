import json
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.worker_publish import response_row, write_claim_slot
from hiringcafe_autoapply.storage.application_repository import QueueError


def test_response_row_replay_and_conflict():
    cells = [
        1,
        "response",
        "request",
        "digest",
        "screening",
        "stamp",
        "url",
        "wrapper",
        "completed",
        "",
        "dispatch",
        "hosted-chatgpt",
        1,
    ]
    assert response_row([["header"]], "dispatch", cells) is None
    assert response_row([["header"], cells], "dispatch", cells) == 2
    with pytest.raises(QueueError, match="conflicts"):
        response_row([["header"], cells, cells], "dispatch", cells)
    other = cells.copy()
    other[1] = "different"
    with pytest.raises(QueueError, match="conflicts"):
        response_row([["header"], other], "dispatch", cells)


def test_slot_replace_requires_exact_claim_and_revision(monkeypatch):
    claim = {"dispatch": {"id": "fixture"}, "claim_nonce": "fixture"}
    wrapper = {"dispatch": {"id": "fixture"}, "response": {"status": "completed"}}
    doc = {
        "revisionId": "expected-revision",
        "tabs": [{"tabProperties": {"tabId": "tab"}, "childTabs": []}],
    }
    body = json.dumps(claim)
    calls = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.worker_publish.read_paragraphs",
        lambda _: [{"text": body}],
    )

    def replace(method, url, **kwargs):
        nonlocal body
        calls.append((method, url, kwargs["json"]["writeControl"]))
        body = kwargs["json"]["requests"][0]["replaceAllText"]["replaceText"]

    client = SimpleNamespace(document=lambda _: doc, call=replace, text=lambda _: body)
    write_claim_slot(client, "slot", claim, wrapper, lambda: calls.append("guard"))
    assert calls == [
        "guard",
        (
            "POST",
            "https://docs.googleapis.com/v1/documents/slot:batchUpdate",
            {"requiredRevisionId": "expected-revision"},
        ),
    ]
    assert json.loads(body) == wrapper
    write_claim_slot(client, "slot", claim, wrapper, lambda: pytest.fail("Replay wrote"))
    body = json.dumps({"unexpected": True})
    with pytest.raises(QueueError, match="exact claim"):
        write_claim_slot(client, "slot", claim, wrapper, lambda: pytest.fail("Conflict wrote"))
