"""Regression checks for preparation pickup, bounded polling and truthful review routing."""

from types import SimpleNamespace

import pytest
from test_bridge import repo, request  # noqa: F401

from hiringcafe_autoapply.services import bridge, orchestration
from hiringcafe_autoapply.services.orchestration import safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError


def offers(repo, count=20):  # noqa: F811
    from datetime import UTC, datetime
    from pathlib import Path

    from hiringcafe_autoapply.models.application import State
    from hiringcafe_autoapply.services.orchestration import issue_request

    result = []
    for index in range(count):
        app = repo.create(f"public-{index}", State.QUEUED, None)
        _, item = issue_request(repo, Path("."), app, "screening", {"index": index})
        dispatch = bridge.reserve_dispatch(repo, item, "worker", index + 2, hourly=True)
        with repo.db as db:
            db.execute(
                "UPDATE bridge_dispatches SET status='published' WHERE id=?", (dispatch["id"],)
            )
        result.append((item, dispatch))
    assert all(item.created_at <= datetime.now(UTC) for item, _ in result)
    return result


def test_twenty_unclaimed_offers_cost_only_two_probes_and_rotate(repo, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    rows = offers(repo)
    queue = SimpleNamespace(repo=repo, view=lambda _: {"vacancy": None})
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(bridge, "pull", lambda *_: [])
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.screening_evidence.validate_screening_context",
        lambda *_: {},
    )
    probes = []
    monkeypatch.setattr(
        bridge, "grant_hourly_claim", lambda *args: probes.append(args[-1]["id"]) or False
    )
    bridge.sync_bridge(queue, settings, None, "worker", publish_pending=True)
    assert len(probes) == 2
    first = set(probes)
    bridge.sync_bridge(queue, settings, None, "worker", publish_pending=True)
    assert len(probes) == 4 and not first.intersection(probes[2:])
    # A real worker hint jumps ahead of the rotating fallback.
    item, dispatch = next((r, d) for r, d in rows if d["id"] in first)
    safe_write(
        tmp_path / "worker-bridge-wake" / f"{dispatch['id']}-claim.json",
        {"request_id": item.request_id, "dispatch_id": dispatch["id"], "kind": "claim"},
    )
    bridge.sync_bridge(queue, settings, None, "worker", publish_pending=True)
    assert dispatch["id"] in probes[4:]
    assert len(probes[4:]) == 3


@pytest.mark.parametrize("kind", ["candidate", "claim", "response"])
def test_watch_routes_saved_actions_and_worker_signals_without_broad_cycle(
    tmp_path, monkeypatch, kind
):
    settings = SimpleNamespace(orchestration_directory=tmp_path, orchestration_poll_seconds=900)
    args = SimpleNamespace(
        command="orchestration-run",
        input=None,
        read_response_tab=False,
        browser_budget=0,
        refresh_quality=False,
        evidence=[],
        watch=True,
        bridge_worker="hosted-chatgpt",
        bridge_receive_only=False,
    )
    broad, targeted = [], []
    monkeypatch.setattr(
        orchestration, "cycle", lambda *_a, **_k: broad.append(1) or {"status": "healthy"}
    )
    monkeypatch.setattr(orchestration, "current_cv_handoff", lambda _: None)
    monkeypatch.setattr(orchestration, "cv_handoff_wake", lambda *_: None)
    monkeypatch.setattr(
        orchestration,
        "advance_candidate_actions",
        lambda _s, ids: targeted.append(("candidate", ids)) or {"status": "done"},
    )
    monkeypatch.setattr(
        orchestration,
        "advance_worker_signals",
        lambda _s, values: targeted.append(("worker", values)) or {"status": "done"},
    )
    waits = []

    def wait(*_):
        if not waits:
            if kind == "candidate":
                name, value = "candidate-action-7.json", {"application_id": 7}
            else:
                name = f"{'b' * 64}-{kind}.json"
                value = {"request_id": "a" * 64, "dispatch_id": "b" * 64, "kind": kind}
            safe_write(tmp_path / "worker-bridge-wake" / name, value)
            waits.append(1)
            return "worker_bridge_changed"
        (tmp_path / "stop.request").touch()
        return "stop_requested"

    monkeypatch.setattr(orchestration, "wait_for_cycle", wait)
    assert orchestration.run(settings, args, lambda _: None) == 0
    assert len(broad) == 1
    assert len(targeted) == 1
    assert targeted[0][0] == ("candidate" if kind == "candidate" else "worker")


def test_malformed_signal_falls_back_without_crashing_runner(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    before = orchestration.bridge_wake_signature(tmp_path)
    safe_write(
        tmp_path / "worker-bridge-wake" / f"{'b' * 64}-claim.json",
        {"request_id": 123, "dispatch_id": "b" * 64, "kind": "claim"},
    )
    assert orchestration.scoped_bridge_wake(settings, before) is None


def test_stale_screening_request_does_not_fail_candidate_action_cycle(monkeypatch):
    from hiringcafe_autoapply.services import screening_evidence

    def stale(*_args, **_kwargs):
        raise QueueError("stale_screening_questions")

    published = []
    monkeypatch.setattr(screening_evidence, "validate_screening_context", stale)
    monkeypatch.setattr(bridge, "publish", lambda *args, **kwargs: published.append(args))
    screening_request = SimpleNamespace(kind="screening")

    result = orchestration.publish_candidate_action_request(
        SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), screening_request
    )

    assert result == "stale_or_blocked_screening_context"
    assert published == []
