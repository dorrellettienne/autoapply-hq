from datetime import UTC, datetime, timedelta

import pytest

from hiringcafe_autoapply.services.employer_recovery_budget import reserve
from hiringcafe_autoapply.services.orchestration import safe_write

STAMP = datetime(2026, 12, 1, tzinfo=UTC)
OFFERS = [{"application_id": i} for i in (1, 2, 3, 4)]


def test_shared_budget_and_restart(tmp_path):
    first = reserve(tmp_path, "local", OFFERS, limit=1, stamp=STAMP)
    assert first["offers"] == OFFERS[:1]
    second = reserve(tmp_path, "hosted", OFFERS, stamp=STAMP + timedelta(minutes=1))
    assert second["offers"] == OFFERS[1:2]
    assert second["remaining"] == 0
    assert reserve(tmp_path, "local", OFFERS, stamp=STAMP + timedelta(minutes=59))["reserved"] == 0
    later = reserve(tmp_path, "hosted", OFFERS, stamp=STAMP + timedelta(hours=1))
    assert later["offers"] == OFFERS[:1]


def test_previous_actual_attempts_count_without_double_count(tmp_path):
    safe_write(
        tmp_path / "destination-attempts" / "1.json",
        {"attempted_at": (STAMP - timedelta(minutes=5)).isoformat()},
    )
    first = reserve(tmp_path, "hosted", OFFERS, stamp=STAMP)
    assert first["offers"] == OFFERS[1:2]
    safe_write(tmp_path / "destination-attempts" / "2.json", {"attempted_at": STAMP.isoformat()})
    second = reserve(tmp_path, "local", OFFERS, stamp=STAMP)
    assert second["reserved"] == 0
    assert second["next_release"] == (STAMP + timedelta(minutes=55)).isoformat()


def test_budget_counts_preexisting_overage(tmp_path):
    for i in range(1, 4):
        safe_write(
            tmp_path / "destination-attempts" / f"{i}.json", {"attempted_at": STAMP.isoformat()}
        )
    assert reserve(tmp_path, "local", OFFERS, stamp=STAMP)["reserved"] == 0


def test_invalid_owner_budget_or_future_ledger_refused(tmp_path):
    with pytest.raises(ValueError):
        reserve(tmp_path, "unknown", OFFERS, stamp=STAMP)
    with pytest.raises(ValueError):
        reserve(tmp_path, "hosted", OFFERS, limit=3, stamp=STAMP)
    reserve(tmp_path, "local", OFFERS, stamp=STAMP)
    with pytest.raises(ValueError):
        reserve(tmp_path, "hosted", OFFERS, stamp=STAMP - timedelta(seconds=1))


def test_deduplicate_offers(tmp_path):
    assert (
        reserve(tmp_path, "hosted", [OFFERS[0], OFFERS[0], OFFERS[1]], stamp=STAMP)["offers"]
        == OFFERS[:2]
    )


def test_ordinary_verification_does_not_spend_research_allocation(tmp_path):
    safe_write(
        tmp_path / "destination-attempts" / "41.json",
        {"strategy": "verification", "attempted_at": STAMP.isoformat()},
    )
    assert reserve(tmp_path, "hosted", OFFERS, stamp=STAMP)["reserved"] == 2


def test_verification_preserves_recent_research_reservation(tmp_path):
    safe_write(
        tmp_path / "destination-attempts" / "1.json",
        {
            "strategy": "verification",
            "attempted_at": STAMP.isoformat(),
            "research_attempted_at": (STAMP - timedelta(minutes=5)).isoformat(),
        },
    )
    result = reserve(tmp_path, "hosted", OFFERS, stamp=STAMP)
    assert result["reserved"] == 1 and result["offers"] == OFFERS[1:2]
