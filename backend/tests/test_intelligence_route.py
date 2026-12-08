import pytest

from hiringcafe_autoapply.services.intelligence_route import route
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.mark.parametrize(
    "stamp,branch,key",
    [
        ("2026-12-01T07:00:00Z", "discovery", "2026-12-01-07"),
        ("2026-12-01T12:00:00Z", "discovery", "2026-12-01-12"),
        ("2026-12-01T17:00:00Z", "discovery_and_rank", "2026-12-01-17"),
        ("2026-12-01T18:00:00Z", "status_only", "2026-12-01-18"),
        ("2027-07-01T16:00:00Z", "discovery_and_rank", "2027-07-01-17"),
        ("2027-07-01T17:00:00Z", "status_only", "2027-07-01-18"),
    ],
)
def test_route_intended_slot_across_seasons(stamp, branch, key):
    assert route(stamp)["branch"] == branch
    assert route(stamp)["slot_key"] == key


@pytest.mark.parametrize(
    "stamp",
    ["2026-12-01T18:00:00", "2026-12-01T13:00:00Z", "2026-12-01T17:03:00Z", "invalid"],
)
def test_invalid_or_unknown_slot_fails_closed(stamp):
    with pytest.raises(QueueError):
        route(stamp)
