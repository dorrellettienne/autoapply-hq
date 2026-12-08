from datetime import UTC, datetime, timedelta

import pytest

from hiringcafe_autoapply.services.orchestration import inspection_retry_at


@pytest.mark.parametrize(
    "availability,accessible,blockers,http_status,delay",
    [
        ("open", True, [], 200, timedelta(days=1)),
        ("closed", False, [], 200, timedelta(days=1)),
        ("open", False, ["application_form_unverified"], 200, timedelta(minutes=10)),
        ("unknown", False, [], 503, timedelta(minutes=10)),
        ("open", False, ["manual_authentication_required"], 200, timedelta(hours=1)),
        ("open", False, ["captcha_or_access_challenge"], 403, timedelta(hours=1)),
        ("open", False, ["employer_access_restricted"], 403, timedelta(hours=1)),
        ("open", False, [], 429, timedelta(days=1)),
        ("unknown", False, [], 429, timedelta(days=1)),
    ],
)
def test_form_progress_does_not_inherit_open_vacancy_delay(
    availability, accessible, blockers, http_status, delay
):
    observed = datetime(2026, 12, 4, 12, tzinfo=UTC)
    observation = {
        "observed_at": observed.isoformat(),
        "availability": availability,
        "form_accessible": accessible,
        "browser_blockers": blockers,
        "http_status": http_status,
    }
    assert inspection_retry_at(observation) == observed + delay


def test_inconclusive_form_retry_precedes_runner_reconciliation_boundary():
    observed = datetime(2026, 12, 4, 12, tzinfo=UTC)
    observation = {
        "observed_at": observed.isoformat(),
        "availability": "unknown",
        "form_accessible": False,
        "browser_blockers": [],
        "http_status": 503,
    }
    assert inspection_retry_at(observation) < observed + timedelta(seconds=900)
