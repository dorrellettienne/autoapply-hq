from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services import orchestration as o
from hiringcafe_autoapply.services.worker_claim import signal_bridge
from hiringcafe_autoapply.services.worker_cv_finish import REVIEW_FIELDS, build_review
from hiringcafe_autoapply.storage.application_repository import QueueError


def test_wake_hint_has_no_private_nonce(tmp_path, monkeypatch):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    before = o.bridge_wake_signature(tmp_path)
    rid, did = "a" * 64, "b" * 64

    def write(_):
        signal_bridge(settings, rid, did, "claim")

    monkeypatch.setattr(o, "sleep", write)
    assert (
        o.wait_for_cycle(
            tmp_path,
            tmp_path / "stop.request",
            30,
            o.recruitment_inbox_signature(tmp_path),
            o.suitability_inbox_signature(tmp_path),
            before,
        )
        == "worker_bridge_changed"
    )
    p = tmp_path / "worker-bridge-wake" / f"{did}-claim.json"
    assert o.read_json(p) == {"request_id": rid, "dispatch_id": did, "kind": "claim"}
    signal_bridge(settings, rid, "bad/id", "response")
    assert len(list(p.parent.glob("*.json"))) == 1


def test_cv_finish_rejects_unverified_or_incomplete_reviews():
    base = dict.fromkeys(REVIEW_FIELDS)
    base.update(
        bullet_outcome="supported",
        bullets=[
            {"original": "* One supported bullet", "draft": "* One supported bullet", "score": 90}
        ],
        claim_evidence=[{"text": "* One supported bullet", "evidence_ids": ["e"]}],
    )

    def check(review, pattern, cv="* One supported bullet"):
        with pytest.raises(QueueError, match=pattern):
            build_review(None, None, None, None, None, cv, review)

    check({"bullet_outcome": "supported"}, "exact completed")
    check(base | {"bullet_outcome": "needs_review"}, "reconciliation")
    check(base | {"bullets": []}, "Separate final")
    check(base, "Review every", cv="* One supported bullet\n* Second bullet")
    check(base | {"bullets": [base["bullets"][0] | {"draft": "* Changed text"}]}, "frozen")
    check(base | {"claim_evidence": []}, "evidence mapping")
