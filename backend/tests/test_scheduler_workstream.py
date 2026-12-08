"""Accelerated scheduler consolidation test: no live automation writes."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hiringcafe_autoapply.services.employer_recovery_budget import reserve
from hiringcafe_autoapply.services.intelligence_route import route


@pytest.mark.parametrize("date", [(2026, 12, 1), (2027, 3, 28), (2027, 10, 31)])
def test_combined_daily_workload_preserves_slots_and_shared_budget(tmp_path, date):
    zone = ZoneInfo("Europe/London")
    start = datetime(*date, 0, tzinfo=zone).astimezone(UTC)
    end = (datetime(*date, 0, tzinfo=zone) + timedelta(days=1)).astimezone(UTC)
    now = start
    observed = []
    attempts = []
    while now < end:
        local = now.astimezone(zone)
        if local.hour in {7, 12, 17, 18}:
            observed.append(route(now.isoformat())["branch"])
        # Existing worker and local runner share one budget. Replayed reservations
        # and duplicate public recovery attempts cannot exceed two per rolling hour.
        offers = [{"application_id": i} for i in range(1, 5)]
        a = reserve(tmp_path, "local", offers, limit=1, stamp=now)
        b = reserve(tmp_path, "hosted", offers, stamp=now + timedelta(minutes=1))
        c = reserve(tmp_path, "hosted", offers, stamp=now + timedelta(minutes=2))
        assert a["reserved"] + b["reserved"] + c["reserved"] <= 2
        ids = [v["application_id"] for r in (a, b, c) for v in r["offers"]]
        assert len(ids) == len(set(ids))
        attempts.extend(ids)
        now += timedelta(hours=1)
    assert observed == ["discovery", "discovery", "discovery_and_rank", "status_only"]
    assert attempts
