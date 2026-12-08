from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services import orchestration, public_posting
from hiringcafe_autoapply.services.application_browser import Destination
from hiringcafe_autoapply.services.employer_inspection import combine


@pytest.mark.parametrize(
    "blocker",
    ["manual_authentication_required", "captcha_or_access_challenge", "browser_navigation_failed"],
)
def test_private_access_failure_retains_public_availability_without_form_claim(blocker):
    public = {"availability": "open", "title_matches": True, "public_listing_verified": True}
    browser = {
        "availability": "unknown",
        "form_accessible": True,
        "fields": [{"name": "untrusted"}],
        "browser_blockers": [blocker],
        "authentication": "required",
    }
    result = combine(public, browser)
    assert result["availability"] == "open"
    assert result["public_listing_verified"]
    assert not result["form_accessible"] and result["fields"] == []
    assert result["browser_blockers"] == [blocker, "application_form_unverified"]
    assert result["authentication"] == "required"


@pytest.mark.parametrize("availability", ["open", "closed"])
def test_actual_browser_result_takes_precedence(availability):
    browser = {"availability": availability, "form_accessible": availability == "open"}
    assert combine({"availability": "open"}, browser) == browser


@pytest.mark.parametrize("status,expected_calls", [(200, 1), (429, 0)])
def test_inspection_connects_public_verification_to_browser_except_rate_limit(
    monkeypatch, status, expected_calls
):
    target = Destination(
        hiringcafe_id="fixture",
        url="https://example.com/job",
        reference="https://example.com/job",
        source="employer_job_board",
    )
    calls, saved = [], []
    public = {
        "availability": "open" if status == 200 else "unknown",
        "http_status": status,
        "destination": "https://example.com/Job",
    }
    monkeypatch.setattr(public_posting, "verify", lambda *_: public)

    def inspect(job, candidate, **kwargs):
        calls.append(str(candidate.url))
        return {"availability": "open", "form_accessible": True, "fields": [{"name": "email"}]}

    monkeypatch.setattr(orchestration, "inspect_browser", inspect)
    monkeypatch.setattr(orchestration, "vacancy_identity", lambda _: "identity")
    monkeypatch.setattr(orchestration, "save_observation", lambda *args: saved.append(args[-1]))
    assert orchestration.inspect_target(
        SimpleNamespace(repo=None), SimpleNamespace(id=1, hiringcafe_id="fixture"), None, target
    )
    assert len(calls) == expected_calls
    if status == 200:
        assert calls == ["https://example.com/Job"]
        assert saved[0]["form_accessible"] and saved[0]["fields"]
