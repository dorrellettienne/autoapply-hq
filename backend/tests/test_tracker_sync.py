"""Exercise the generated tracker write/recovery lifecycle without a live write."""

from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services import tracker_sync as tracker
from hiringcafe_autoapply.services.ops_dashboard import HEADERS
from hiringcafe_autoapply.services.orchestration import read_json, safe_write
from hiringcafe_autoapply.storage.application_repository import QueueError


def plan(*rows):
    values = [HEADERS, *rows]
    return {"rows": values, "fingerprint": fingerprint(values)}


def row(identifier, title):
    return [
        identifier,
        "Example",
        title,
        78,
        "open",
        "unknown",
        "",
        "queued",
        "not_assessed",
        "attention",
        "stamp",
    ]


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    folder = tmp_path / "dashboard"
    baseline = plan(row(1, "Old"), row(2, "Remove"))
    candidate = plan(row(1, "=literal, not formula"))
    remote = {"rows": baseline["rows"]}
    safe_write(folder / "tracker-verified.json", baseline)
    monkeypatch.setattr(tracker, "remote_rows", lambda _: remote["rows"])
    monkeypatch.setattr(tracker, "projection", lambda _: {})
    monkeypatch.setattr(tracker, "tracker_rows", lambda _: candidate)
    return settings, folder, baseline, candidate, remote


def test_changed_projection_requires_exact_readback_and_clears_old_tail(scenario):
    settings, folder, baseline, candidate, remote = scenario
    result = tracker.sync(settings, "prepare")
    assert result["status"] == "prepared_not_written"
    assert result["range"] == "A1:K3"
    assert result["sheet_id"] == tracker.SHEET_ID
    assert read_json(folder / "tracker-verified.json") == baseline
    assert read_json(folder / "tracker-pending.json") == candidate
    assert tracker.sync(settings, "prepare") == result
    with pytest.raises(QueueError, match="not yet verified"):
        tracker.sync(settings, "verify")
    remote["rows"] = candidate["rows"]
    assert tracker.sync(settings, "verify")["status"] == "tracker_sync_verified"
    assert read_json(folder / "tracker-verified.json") == candidate
    assert not (folder / "tracker-pending.json").exists()
    assert tracker.sync(settings, "prepare")["status"] == "unchanged"


def test_interrupted_write_reconciles_only_exact_remote_snapshot(scenario):
    settings, folder, baseline, candidate, remote = scenario
    tracker.sync(settings, "prepare")
    remote["rows"] = plan(row(1, "Unexpected third-party edit"))["rows"]
    with pytest.raises(QueueError, match="Uncertain prior tracker update"):
        tracker.sync(settings, "prepare")
    assert read_json(folder / "tracker-verified.json") == baseline
    assert read_json(folder / "tracker-pending.json") == candidate
    remote["rows"] = candidate["rows"]
    assert tracker.sync(settings, "prepare")["status"] == "previous_write_reconciled"
    assert read_json(folder / "tracker-verified.json") == candidate


def test_external_change_without_pending_is_not_overwritten(scenario):
    settings, folder, baseline, _, remote = scenario
    remote["rows"] = plan(row(1, "External change"))["rows"]
    with pytest.raises(QueueError, match="changed outside"):
        tracker.sync(settings, "prepare")
    assert read_json(folder / "tracker-verified.json") == baseline
    assert not (folder / "tracker-pending.json").exists()
