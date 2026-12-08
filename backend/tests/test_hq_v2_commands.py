import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from hiringcafe_autoapply.services import hq_v2, hq_v2_commands

STAMP = "2026-12-02T12:00:00.000Z"
CURRENT = {
    "generated_at": STAMP,
    "vacancies": [
        {"id": 11, "source_id": "fixture-role-1", "employer": "Example Systems"},
    ],
    "applications": [
        {"id": 7, "vacancy_id": 11, "stage": "awaiting_preparation"},
    ],
}


@pytest.fixture(autouse=True)
def isolated_command_claims(monkeypatch):
    # These adapter fixtures have no databases. Exercise claim enforcement
    # separately through the real shared guard.
    from contextlib import contextmanager
    from types import SimpleNamespace

    @contextmanager
    def opened(settings):
        yield SimpleNamespace()

    from hiringcafe_autoapply.services import local_hq, worker_claim

    monkeypatch.setattr(worker_claim, "open_queue", opened)
    monkeypatch.setattr(local_hq, "active_claim", lambda *args: False)
    monkeypatch.setattr(local_hq, "wake_after_action", lambda *args: None)
    monkeypatch.setattr(hq_v2, "command_application_state", lambda *args: None)


def command(action, application_id=7, payload=None, **extra):
    return {
        "id": "a9a81a0a-a7f4-4d7e-a601-5c6718dbed01",
        "action": action,
        "application_id": application_id,
        "payload": payload or {},
        "expected_generated_at": STAMP,
        **extra,
    }


def test_interested_uses_existing_add_command_only_for_scoped_vacancy():
    from types import SimpleNamespace

    from hiringcafe_autoapply.services import bridge, local_hq

    settings = SimpleNamespace(orchestration_directory=Path("fixture-orchestration"))
    with (
        patch.object(hq_v2_commands, "run_cli", return_value=[{"id": 8}]) as run,
        patch.object(local_hq, "writable_queue"),
        patch.object(local_hq, "policy_context", return_value=(set(), set(), "policy-fence")),
        patch.object(bridge, "authorise_interest") as consent,
        patch.object(local_hq, "safe_write") as wake,
    ):
        result = hq_v2_commands.dispatch_v2(
            settings, command("interested", 0, {"source_id": "fixture-role-1"}), current=CURRENT
        )
        assert result == {"status": "preparation_authorised", "application_id": 8}
        run.assert_called_once_with("application-add", "fixture-role-1")
        assert consent.call_args.kwargs["expected_policy"] == "policy-fence"
        assert consent.call_args.args[2] == 8
        assert wake.call_args.args[1]["kind"] == "candidate_interest"


def test_decline_rechecks_projection_stage_then_uses_validated_transition():
    with patch.object(
        hq_v2_commands,
        "run_cli",
        side_effect=[
            {"application": {"state": "queued"}},
            {"id": 7, "state": "withdrawn"},
        ],
    ) as run:
        result = hq_v2_commands.dispatch_v2(
            object(),
            command(
                "decline",
                7,
                {
                    "source_id": "fixture-role-1",
                    "expected_state": "awaiting_preparation",
                },
            ),
            current=CURRENT,
        )
    assert result["state"] == "withdrawn"
    assert run.call_args_list[-1].args == (
        "application-transition",
        "7",
        "withdrawn",
        "--from-state",
        "queued",
    )


def test_stale_and_protected_scope_fail_before_any_backend_handler():
    with (
        patch.object(hq_v2_commands, "run_cli") as run,
        patch.object(hq_v2_commands, "dispatch") as dispatch,
    ):
        with pytest.raises(ValueError, match="stale"):
            hq_v2_commands.dispatch_v2(
                object(),
                command(
                    "priority",
                    payload={"value": 1},
                    expected_generated_at="2026-12-02T11:55:00.000Z",
                ),
                current=CURRENT,
            )
        protected = {**CURRENT, "vacancies": [{**CURRENT["vacancies"][0], "employer": "NCC Group"}]}
        with pytest.raises(ValueError, match="excluded"):
            hq_v2_commands.dispatch_v2(
                object(),
                command("interested", 0, {"source_id": "fixture-role-1"}),
                current=protected,
            )
        with pytest.raises(ValueError, match="excluded"):
            hq_v2_commands.dispatch_v2(
                object(), command("priority", payload={"value": 1}), current=protected
            )
    run.assert_not_called()
    dispatch.assert_not_called()


def test_recurring_screening_answer_uses_validated_cli_and_removes_temporary_payload():
    observed = {}

    def cli(*args):
        observed["args"] = args
        observed["value"] = json.loads(Path(args[1]).read_text(encoding="utf-8"))
        return {"question_id": "notice_period", "scope": "recurring", "category": "notice_period"}

    payload = {
        "question_id": "notice_period",
        "value": "Four weeks",
        "source": "Candidate confirmed in AutoApply HQ",
        "scope": "recurring",
        "category": "notice_period",
    }
    with patch.object(hq_v2_commands, "run_cli", side_effect=cli):
        result = hq_v2_commands.dispatch_v2(
            object(), command("screening", payload=payload), current=CURRENT
        )
    path = Path(observed["args"][1])
    assert not path.exists()
    assert observed["value"] == payload
    assert result["scope"] == "recurring"


def test_exact_approval_rechecks_materials_version_and_delegates_to_existing_handler():
    payload = {"fingerprint": "a" * 64, "materials_version": 3, "manual": True}
    with (
        patch.object(
            hq_v2_commands, "run_cli", return_value={"application": {"materials_version": 3}}
        ),
        patch.object(
            hq_v2_commands, "dispatch", return_value={"fingerprint": "a" * 64}
        ) as dispatch,
    ):
        result = hq_v2_commands.dispatch_v2(
            object(), command("approve", payload=payload), current=CURRENT
        )
    assert result["materials_version"] == 3
    assert json.loads(dispatch.call_args.args[1]["payload"]) == payload


def test_v2_duplicate_delivery_never_reexecutes_business_handler():
    journal = sqlite3.connect(":memory:")
    delivered = []

    def sender(_origin, body, _secret, _token):
        delivered.append(body)
        return {"status": "accepted"}

    site_command = {
        "id": "a9a81a0a-a7f4-4d7e-a601-5c6718dbed01",
        "action": "priority",
        "application_id": 7,
        "payload": {"value": 3},
        "expected_generated_at": STAMP,
    }
    with (
        patch.object(hq_v2, "send_projection_request", side_effect=sender),
        patch.object(hq_v2_commands, "dispatch_v2", return_value={"updated": True}) as dispatch,
    ):
        hq_v2._process_site_commands(
            object(), journal, [site_command], CURRENT, "synthetic", "synthetic"
        )
        hq_v2._process_site_commands(
            object(), journal, [site_command], CURRENT, "synthetic", "synthetic"
        )
    assert dispatch.call_count == 1
    assert [row["status"] for row in delivered if row["kind"] == "result"] == [
        "completed",
        "completed",
    ]


@pytest.mark.parametrize(
    "verb", ["history", "screening", "decline", "interested", "prepare", "approve"]
)
def test_legacy_mutations_use_shared_worker_conflicts(monkeypatch, verb):
    from hiringcafe_autoapply.services import local_hq

    monkeypatch.setattr(local_hq, "active_claim", lambda *args: True)
    with patch.object(hq_v2_commands, "run_cli") as run:
        with pytest.raises(Exception, match="worker is currently processing"):
            hq_v2_commands.dispatch_v2(object(), command(verb), current=CURRENT)
        run.assert_not_called()


def test_lost_acknowledgement_reuses_durable_result_without_reexecuting():
    journal = sqlite3.connect(":memory:")
    fail = [True]
    delivered = []

    def sender(url, value, *args):
        if value["kind"] == "result":
            if fail[0]:
                fail[0] = False
                raise OSError("isolated lost acknowledgement")
            delivered.append(value["status"])
        return {"status": "accepted"}

    with (
        patch.object(hq_v2, "send_projection_request", side_effect=sender),
        patch.object(hq_v2_commands, "dispatch_v2", return_value={"updated": True}) as dispatch,
    ):
        with pytest.raises(OSError):
            hq_v2._process_site_commands(
                object(), journal, [command("priority")], CURRENT, "fixture", "fixture"
            )
        hq_v2._process_site_commands(
            object(), journal, [command("priority")], CURRENT, "fixture", "fixture"
        )
        assert dispatch.call_count == 1
        assert delivered and all(status == "completed" for status in delivered)
    journal.close()
