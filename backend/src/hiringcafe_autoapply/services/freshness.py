"""Shared rolling posting-age policy. Discovery time is never a posting date."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

LABELS = {
    "fresh": "Last 24 hours",
    "recent": "24 hours to 7 days",
    "unknown": "Posting date unverified",
    "older": "Older than 7 days",
}
ORDER = {"fresh": 0, "recent": 1, "unknown": 2, "older": 3}


def bucket(posted, now=None):
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if isinstance(posted, str):
        try:
            posted = (
                date.fromisoformat(posted)
                if len(posted) == 10
                else datetime.fromisoformat(posted.replace("Z", "+00:00"))
            )
        except ValueError:
            return "unknown"
    if isinstance(posted, datetime):
        if posted.utcoffset() is None or posted > now:
            return "unknown"
        age = now - posted.astimezone(UTC)
        return (
            "fresh"
            if age <= timedelta(hours=24)
            else "recent"
            if age <= timedelta(days=7)
            else "older"
        )
    if isinstance(posted, date):
        # Date-only evidence cannot establish an exact rolling 24-hour age.
        zone = ZoneInfo("Europe/London")
        start = datetime.combine(posted, datetime.min.time(), zone)
        end = datetime.combine(posted + timedelta(days=1), datetime.min.time(), zone)
        if end <= now - timedelta(days=7):
            return "older"
        if start >= now - timedelta(days=7) and end <= now - timedelta(hours=24):
            return "recent"
    return "unknown"


def job_bucket(job, now=None):
    return bucket(getattr(job, "posted_at", None), now)


def rank(job, now=None):
    return ORDER[job_bucket(job, now)]


def automatic_age_allowed(job, now, *, fresh_pending=False):
    age = job_bucket(job, now)
    return age == "fresh" or (age == "recent" and not fresh_pending)


def posted_label(posted, now=None):
    if isinstance(posted, datetime) and posted.utcoffset() is not None:
        return posted.astimezone(ZoneInfo("Europe/London")).strftime("%d %b %Y, %H:%M UK")
    return f"{posted} (date only)" if isinstance(posted, date) else "Unverified"
