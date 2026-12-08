"""Site adapter boundaries and duplicate-command regression checks."""

import json
import sqlite3

import pytest

from hiringcafe_autoapply.services import hq


@pytest.mark.parametrize("action", [*hq.ACTIONS, "prepare", "submit", "anything"])
def test_excluded_employer_commands_never_reach_backend(monkeypatch, action):
    calls = []

    def cli(*args):
        calls.append(args)
        return [{"id": 8, "employer": "Example excluded employer"}]

    monkeypatch.setattr(hq, "run_cli", cli)
    monkeypatch.setattr(hq, "protected", lambda employer: employer == "Example excluded employer")
    with pytest.raises(ValueError, match="Employer is excluded by candidate policy"):
        hq.dispatch(None, {"action": action, "applicationId": 8})
    assert calls == [("application-queue",)]


def test_no_arbitrary_cli_dispatch(monkeypatch):
    monkeypatch.setattr(hq, "run_cli", lambda *args: [{"id": 2, "employer": "Synthetic Employer"}])
    with pytest.raises(ValueError, match="Unsupported"):
        hq.dispatch(None, {"action": "application-submission-execute", "applicationId": 2})


@pytest.mark.parametrize("value", [True, "20", -101, 101])
def test_priority_requires_bounded_integer(monkeypatch, value):
    monkeypatch.setattr(hq, "run_cli", lambda *args: [{"id": 2, "employer": "Synthetic Employer"}])
    with pytest.raises(ValueError, match="priority"):
        hq.dispatch(
            None,
            {"action": "priority", "applicationId": 2, "payload": json.dumps({"value": value})},
        )


def test_uncertain_local_command_is_never_executed_again(monkeypatch):
    journal = sqlite3.connect(":memory:")
    journal.execute("CREATE TABLE commands (id TEXT PRIMARY KEY,status TEXT,result TEXT)")
    journal.execute("INSERT INTO commands VALUES ('one','blocked','{}')")
    requests = []
    monkeypatch.setattr(hq, "snapshot", lambda settings: {})
    monkeypatch.setattr(
        hq,
        "exchange",
        lambda config, value: (
            requests.append(value)
            or ({"commands": [{"id": "one"}]} if value["kind"] == "exchange" else {})
        ),
    )

    def forbidden(*args):
        raise AssertionError("Duplicate command executed")

    monkeypatch.setattr(hq, "dispatch", forbidden)
    hq.cycle({}, None, journal)
    assert requests[-1]["status"] == "blocked"


def test_review_uses_existing_manual_review_command(monkeypatch):
    calls = []

    def cli(*args):
        calls.append(args)
        if args == ("application-queue",):
            return [{"id": 2, "employer": "Synthetic Employer"}]
        return {"fingerprint": "0" * 64}

    monkeypatch.setattr(hq, "run_cli", cli)
    assert hq.dispatch(None, {"action": "review", "applicationId": 2})["fingerprint"]
    assert calls[-1] == ("application-submission-review", "2", "--manual")


def test_preparation_staging_does_not_take_runner_lock(monkeypatch):
    monkeypatch.setattr(hq, "run_cli", lambda *args: [{"id": 2, "employer": "Synthetic Employer"}])
    monkeypatch.setattr(hq, "prepare", lambda settings, app_id: {"request_id": "existing"})

    def lock_forbidden(*args):
        raise AssertionError("Private queue staging must not stop an active runner")

    monkeypatch.setattr(hq, "runner_lock", lock_forbidden)
    assert hq.dispatch(None, {"action": "prepare", "applicationId": 2}) == {
        "request_id": "existing"
    }


def test_backend_queue_error_returns_blocked_and_processes_next_command(monkeypatch):
    journal = sqlite3.connect(":memory:")
    journal.execute("CREATE TABLE commands (id TEXT PRIMARY KEY,status TEXT,result TEXT)")
    values = []
    monkeypatch.setattr(hq, "snapshot", lambda settings: {})
    monkeypatch.setattr(
        hq,
        "exchange",
        lambda config, value: (
            values.append(value)
            or (
                {"commands": [{"id": "bad"}, {"id": "next"}]} if value["kind"] == "exchange" else {}
            )
        ),
    )

    def dispatch(settings, command):
        if command["id"] == "bad":
            raise hq.QueueError("Backend eligibility refused")
        return {"ok": True}

    monkeypatch.setattr(hq, "dispatch", dispatch)
    hq.cycle({}, None, journal)
    assert [(v["id"], v["status"]) for v in values if v["kind"] == "result"] == [
        ("bad", "blocked"),
        ("next", "succeeded"),
    ]


def test_lost_receipt_is_resent_without_repeating_side_effect(monkeypatch):
    journal = sqlite3.connect(":memory:")
    journal.execute("CREATE TABLE commands (id TEXT PRIMARY KEY,status TEXT,result TEXT)")
    journal.execute("INSERT INTO commands VALUES ('finished','succeeded','{}')")
    calls = []
    monkeypatch.setattr(hq, "snapshot", lambda settings: {})
    monkeypatch.setattr(
        hq, "exchange", lambda config, value: calls.append(value) or {"commands": []}
    )
    monkeypatch.setattr(
        hq, "dispatch", lambda *args: pytest.fail("A durable command must never be repeated")
    )
    hq.cycle({}, None, journal)
    hq.cycle({}, None, journal)
    assert len([v for v in calls if v["kind"] == "result"]) == 1


def test_quality_without_materials_reports_waiting(monkeypatch):
    def cli(*args):
        if args[0] == "application-queue":
            return [{"id": 2, "employer": "Synthetic Employer"}]
        assert args == ("application-show", "2")
        return {"application": {"materials_version": None}}

    monkeypatch.setattr(hq, "run_cli", cli)
    assert hq.dispatch(None, {"action": "quality", "applicationId": 2})["status"] == (
        "awaiting_materials"
    )


def test_quality_uses_registered_materials_version(monkeypatch):
    calls = []

    def cli(*args):
        calls.append(args)
        if args[0] == "application-queue":
            return [{"id": 2, "employer": "Synthetic Employer"}]
        if args[0] == "application-show":
            return {"application": {"materials_version": 3}}
        return {"outcome": "verified"}

    monkeypatch.setattr(hq, "run_cli", cli)
    assert hq.dispatch(None, {"action": "quality", "applicationId": 2})["outcome"] == "verified"
    assert calls[-1] == ("application-quality-show", "2", "--materials-version", "3")


def test_no_active_named_employer_exclusion():
    assert not hq.protected("NCC Group")
    assert not hq.protected("Example")


def test_site_snapshot_includes_metadata_only_workflow(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from hiringcafe_autoapply.models.application import State
    from hiringcafe_autoapply.storage.application_repository import APPLICATION_SCHEMA

    path = tmp_path / "apps.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(APPLICATION_SCHEMA)
        app = hq.ApplicationRepository(db).create("fixture", State.QUEUED, None)
    row = {"id": app.id, "employer": "Example", "state": "queued", "issues": []}
    monkeypatch.setattr(hq, "run_cli", lambda *args: [row.copy()])
    monkeypatch.setattr(hq, "policy_proposal", lambda *a: None)
    settings = SimpleNamespace(
        application_database_path=path,
        google_cv_document_id="master",
        bridge_folder_id="folder",
        dry_run=True,
    )
    snapshot = hq.snapshot(settings)
    assert snapshot["applications"] == [row | {"protected": False}]
    assert snapshot["workflow"][str(app.id)]["next_action"] == "review_policy"
    assert not snapshot["submission_enabled"]
    assert set(snapshot["workflow"][str(app.id)]) == {
        "group",
        "status",
        "next_action",
        "preparation_state",
    }
