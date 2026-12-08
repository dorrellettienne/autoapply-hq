from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from hiringcafe_autoapply.services.freshness import bucket, job_bucket, rank


def test_rolling_age_boundaries_and_unknowns():
    now = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
    assert bucket(now, now) == "fresh"
    assert bucket(now - timedelta(hours=24), now) == "fresh"
    assert bucket(now - timedelta(hours=24, microseconds=1), now) == "recent"
    assert bucket(now - timedelta(days=7), now) == "recent"
    assert bucket(now - timedelta(days=7, microseconds=1), now) == "older"
    assert bucket(now + timedelta(seconds=1), now) == "unknown"
    assert bucket(now.replace(tzinfo=None), now) == "unknown"
    assert bucket(date(2026, 12, 1), now) == "unknown"
    assert bucket(date(2026, 11, 30), now) == "unknown"
    assert bucket(date(2026, 11, 28), now) == "recent"
    assert bucket(date(2026, 11, 20), now) == "older"
    assert job_bucket(SimpleNamespace(posted_at=None, discovered_at=now), now) == "unknown"


def test_dst_and_rank():
    zone = ZoneInfo("Europe/London")
    now = datetime(2026, 10, 25, 12, tzinfo=zone)
    posted = datetime(2026, 10, 24, 12, tzinfo=zone)
    assert bucket(posted, now) == "recent"
    jobs = [SimpleNamespace(posted_at=x) for x in (posted, None, now, now - timedelta(days=8))]
    assert [job_bucket(j, now) for j in sorted(jobs, key=lambda j: rank(j, now))] == [
        "fresh",
        "recent",
        "unknown",
        "older",
    ]
