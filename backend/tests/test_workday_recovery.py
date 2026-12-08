import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services import workday_recovery as w
from hiringcafe_autoapply.services.employer_feed_recovery import adapter_for

PATH = "/job/Remote-GBR/Associate-Data-Product-Owner_R2601526"
URL = "https://wiley.wd1.myworkdayjobs.com/wiley_careers" + PATH
ROW = {"title": "Associate Data Product Owner", "externalPath": PATH, "bulletFields": ["R2601526"]}
DETAIL = {
    "hiringOrganization": {"name": "John Wiley & Sons Ltd."},
    "jobPostingInfo": {
        "title": ROW["title"],
        "jobReqId": "R2601526",
        "externalUrl": URL,
        "posted": True,
        "canApply": True,
        "startDate": "2026-12-01",
        "country": {"descriptor": "United Kingdom"},
        "location": "Remote, GBR",
        "additionalLocations": ["Oxford, GBR", "London, GBR"],
        "remoteType": "Remote",
    },
}


def job():
    return SimpleNamespace(
        employer="Wiley",
        title=ROW["title"],
        hiringcafe_id="synthetic",
        location="United Kingdom or Oxford or London",
        working_arrangement="remote",
        posted_at=datetime(2026, 12, 1, tzinfo=UTC),
        requisition_verified=False,
        employer_requisition_id=None,
    )


def test_workday_exact_public_candidate():
    j = job()
    assert adapter_for("Wiley") == "workday"
    assert (
        w.lookup(
            j,
            search=lambda *_: {"total": 1, "jobPostings": [ROW]},
            get=lambda _: json.dumps(DETAIL),
        )["destination"]["url"]
        == URL
    )
    candidate = w.verified_detail(j, w.BOARDS["wiley"], ROW, DETAIL)
    assert w.confirm_candidate(j, candidate, get=lambda _: json.dumps(DETAIL))
    assert (
        w.lookup(
            j,
            search=lambda *_: {"total": 2, "jobPostings": [ROW, ROW]},
            get=lambda _: pytest.fail("ambiguous"),
        )["status"]
        == "no_exact_public_match"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Data Product Owner"},
        {"canApply": False},
        {"posted": False},
        {"country": {"descriptor": "United States"}},
        {"remoteType": "Onsite"},
        {"startDate": "2026-11-30"},
        {"jobReqId": "wrong"},
        {"externalUrl": "https://unrelated.example.com/job"},
    ],
)
def test_reject_mismatched_public_metadata(change):
    assert (
        w.verified_detail(
            job(),
            w.BOARDS["wiley"],
            ROW,
            DETAIL | {"jobPostingInfo": DETAIL["jobPostingInfo"] | change},
        )
        is None
    )


def test_reject_wrong_employer_and_path():
    assert (
        w.verified_detail(
            job(), w.BOARDS["wiley"], ROW, DETAIL | {"hiringOrganization": {"name": "Other"}}
        )
        is None
    )
    for path in (
        "/job/../other",
        "/job/%2e%2e/other",
        "//evil.example.com/job",
        "/job/foo?secret=x",
    ):
        assert (
            w.lookup(
                job(),
                search=lambda *_, path=path: {
                    "total": 1,
                    "jobPostings": [ROW | {"externalPath": path}],
                },
                get=lambda _: pytest.fail("unsafe path"),
            )["status"]
            == "no_exact_public_match"
        )


def test_exact_evidenced_workday_url_supports_unregistered_employers_and_explicit_remote_location():
    from hiringcafe_autoapply.services.application_browser import Destination

    j = job()
    j.employer = "Example"
    url = "https://example.wd5.myworkdayjobs.com/External" + PATH
    candidate = Destination(
        hiringcafe_id=j.hiringcafe_id, url=url, reference=url, source="employer_job_board"
    )
    info = DETAIL | {
        "hiringOrganization": {"name": "Example UK Ltd"},
        "jobPostingInfo": DETAIL["jobPostingInfo"] | {
            "externalUrl": url, "remoteType": None, "location": "Remote, United Kingdom",
        },
    }
    assert w.confirm_candidate(j, candidate, get=lambda _: json.dumps(info))
    wrong = info | {"hiringOrganization": {"name": "Unrelated Ltd"}}
    assert not w.confirm_candidate(j, candidate, get=lambda _: json.dumps(wrong))
    wrong = info | {"jobPostingInfo": info["jobPostingInfo"] | {"location": "London, UK"}}
    assert not w.confirm_candidate(j, candidate, get=lambda _: json.dumps(wrong))


def test_public_listing_verification_does_not_claim_accessible_or_approved_application(monkeypatch):
    from hiringcafe_autoapply.services.application_browser import Destination

    j = job()
    candidate = Destination(
        hiringcafe_id=j.hiringcafe_id, url=URL, reference=URL, source="employer_job_board"
    )
    monkeypatch.setattr(
        w, "confirm_candidate",
        lambda job, candidate: w.verified_detail(job, w.BOARDS["wiley"], ROW, DETAIL) is not None,
    )
    result = {
        "platform": "workday", "availability": "unknown", "form_accessible": False,
        "authentication": "required", "fields": [],
        "browser_blockers": [
            "application_availability_unverified", "manual_authentication_required",
            "application_form_unverified",
        ],
    }
    checked = w.public_observation(j, candidate, result)
    assert checked["availability"] == "open"
    assert checked["public_listing_verified"] is True
    assert checked["form_accessible"] is False
    assert checked["authentication"] == "required"
    assert checked["fields"] == []
    assert checked["browser_blockers"] == [
        "manual_authentication_required", "application_form_unverified",
    ]
    assert result["availability"] == "unknown"
    closed = w.public_observation(j, candidate, result | {"availability": "closed"})
    assert closed["availability"] == "closed"
