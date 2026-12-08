"""Restart regression: real process ownership and immutable recovery boundaries."""

import json
from types import SimpleNamespace

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services import cv_recovery, runtime
from hiringcafe_autoapply.services import restart_recovery as recovery
from hiringcafe_autoapply.services.orchestration import read_json


def test_supervisor_restarts_only_failed_child_with_backoff(tmp_path):
    ticks = [0]
    created = []

    class Process:
        def __init__(self, name):
            self.name = name
            self.pid = len(created) + 100
            self.dead = False

        def poll(self):
            return 1 if self.dead else None

        def terminate(self):
            self.dead = True

    def launch(args, **kwargs):
        assert kwargs["env"]["HIRINGCAFE_DRY_RUN"] == "true"
        p = Process("hq" if args[-1].endswith(".hq") else "runner")
        created.append(p)
        return p

    def wait(seconds):
        ticks[0] += seconds
        if ticks[0] == 2:
            created[0].dead = True
        if ticks[0] >= 8:
            for p in created:
                p.dead = True

    runtime.supervise(
        tmp_path, popen=launch, clock=lambda: ticks[0], wait=wait, should_stop=lambda: ticks[0] >= 8
    )
    assert [p.name for p in created] == ["hq", "runner", "hq"]
    assert read_json(tmp_path / "data/runtime/status.json")["status"] == "stopped"


def test_missing_review_stages_only_with_bound_capture_permit(tmp_path, monkeypatch):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    did = "b" * 64
    permit = {"dispatch_id": did, "request_id": "a" * 64}
    verified = {
        "status": "capture_verified_review_missing",
        "permit": permit,
        "permit_fingerprint": fingerprint(permit),
    }
    monkeypatch.setattr(cv_recovery, "signal_bridge", lambda *args: None)
    assert (
        cv_recovery.stage(settings, did, verified, allow_missing_review=True)["status"]
        == "recovery_staged"
    )
    assert cv_recovery.active(settings) == did
    assert not (tmp_path / "cv-handoff/plans" / (did + ".json")).exists()


def test_reconciliation_defers_to_existing_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(cv_recovery, "active", lambda _: "b" * 64)
    result = recovery.reconcile(None, SimpleNamespace(orchestration_directory=tmp_path), None)
    assert result == {"status": "existing_handoff_resuming"}


def test_handed_off_recovery_no_longer_blocks_normal_worker(tmp_path):
    did = "b" * 64
    target = cv_recovery.journal_path(SimpleNamespace(orchestration_directory=tmp_path), did)
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"status": "handed_off"}))
    assert cv_recovery.active(SimpleNamespace(orchestration_directory=tmp_path)) is None


def test_status_file_contention_does_not_stop_children(tmp_path, monkeypatch):
    ticks = [0]
    children = []
    writes = []
    original = runtime.safe_write

    def write(path, value):
        if path.name == "status.json" and value["status"] == "running":
            writes.append(value)
            if len(writes) == 1:
                raise PermissionError("Windows reader temporarily holds status file")
        original(path, value)

    class Child:
        pid = 123
        dead = False

        def poll(self):
            return 0 if self.dead else None

        def terminate(self):
            self.dead = True

    def launch(*args, **kwargs):
        child = Child()
        children.append(child)
        return child

    def wait(seconds):
        ticks[0] += seconds
        if ticks[0] >= 4:
            for child in children:
                child.dead = True

    monkeypatch.setattr(runtime, "safe_write", write)
    runtime.supervise(
        tmp_path, popen=launch, clock=lambda: ticks[0], wait=wait, should_stop=lambda: ticks[0] >= 4
    )
    assert len(children) == 2
    assert len(writes) == 2
    assert read_json(tmp_path / "data/runtime/status.json")["status"] == "stopped"
