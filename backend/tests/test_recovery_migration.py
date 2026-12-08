from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.recovery_migration import route, run
from hiringcafe_autoapply.storage.application_repository import QueueError

STAMP = datetime(2026, 12, 1, 17, 4, tzinfo=UTC)
SLOT = "2026-12-01T17:00:00Z"


def test_standalone_remains_sole_owner_even_when_execute_requested(tmp_path):
    s = SimpleNamespace(orchestration_directory=tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Shadow mode may not reserve or call the planner")

    result = run(
        s,
        SLOT,
        "enabled",
        "registered",
        execute=True,
        stamp=STAMP,
        planner=forbidden,
        allocator=forbidden,
    )
    assert result["status"] == "shadow_only"
    assert not result["reserved"] and not result["offers"]


@pytest.mark.parametrize("state", ["capture_ready", "claim_written", "context_ready", "unknown"])
def test_ai_continuity_protected(state, tmp_path):
    s = SimpleNamespace(orchestration_directory=tmp_path)
    result = run(s, SLOT, "paused", state, execute=True, stamp=STAMP)
    assert result["status"] in {"deferred_for_ai_continuity", "ai_outcome_unverified"}
    assert not result["offers"]


def test_unknown_owner_cannot_allocate(tmp_path):
    result = run(
        SimpleNamespace(orchestration_directory=tmp_path),
        SLOT,
        "unknown",
        "registered",
        execute=True,
        stamp=STAMP,
    )
    assert result["status"] == "ownership_unverified"
    assert not result["offers"]


def test_one_occurrence_and_shared_budget_after_verified_cutover(tmp_path):
    s = SimpleNamespace(orchestration_directory=tmp_path)

    def plan(_):
        return {
            "offers": [{"application_id": 1}, {"application_id": 2}, {"application_id": 3}],
            "counts": {"missing_employer_destination": 3},
        }

    first = run(s, SLOT, "paused", "registered", execute=True, stamp=STAMP, planner=plan)
    assert first["reserved"] == 2
    second = run(
        s,
        SLOT,
        "paused",
        "registered",
        execute=True,
        stamp=STAMP + timedelta(minutes=1),
        planner=plan,
    )
    assert second["status"] == "occurrence_already_consumed" and second["reserved"] == 0


def test_crash_before_budget_result_never_replays_reservation(tmp_path):
    s = SimpleNamespace(orchestration_directory=tmp_path)

    def fail(*args, **kwargs):
        raise OSError("unknown reservation outcome")

    def plan(_):
        return {"offers": [{"application_id": 1}], "counts": {}}

    with pytest.raises(OSError):
        run(
            s, SLOT, "paused", "registered", execute=True, stamp=STAMP, planner=plan, allocator=fail
        )
    result = run(s, SLOT, "paused", "registered", execute=True, stamp=STAMP, planner=plan)
    assert result["status"] == "occurrence_already_consumed"


def test_early_pickup_uses_intended_occurrence():
    result = route(SLOT, "enabled", "registered", STAMP - timedelta(minutes=9))
    assert result["slot"] == "20261201T170000Z"
    with pytest.raises(QueueError):
        route(SLOT, "enabled", "registered", STAMP + timedelta(hours=1))
