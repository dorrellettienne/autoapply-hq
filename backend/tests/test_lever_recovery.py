import json
from datetime import UTC, datetime, timedelta

import pytest
import requests

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.lever_recovery import BOARDS, candidate_for, lookup
from hiringcafe_autoapply.storage.application_repository import QueueError

ID = "caafdfb5-b08d-4241-aa65-a67e8904960e"
BASE = f"https://jobs.lever.co/pigment/{ID}"
PAGE = '<a href="https://jobs.lever.co/pigment?location=London">London</a>'
MILLISECONDS = 1789996757150


@pytest.fixture
def scenario():
    job = Job(
        hiringcafe_id="fixture",
        discovery_source="public",
        employer="Pigment",
        title="Product Support Specialist",
        location="London, UK",
        working_arrangement="hybrid",
        posted_at=datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=MILLISECONDS),
    )
    row = dict(
        id=ID,
        text=job.title,
        categories={"location": "London"},
        workplaceType="hybrid",
        createdAt=MILLISECONDS,
        hostedUrl=BASE,
        applyUrl=BASE + "/apply",
    )
    return job, row


def test_exact_match_and_same_title_in_other_city(scenario):
    job, row = scenario
    candidate = candidate_for(
        job, BOARDS["pigment"], PAGE, [row, row | {"categories": {"location": "Toronto"}}]
    )
    assert str(candidate.url) == BASE + "/apply"
    assert candidate.hiringcafe_id == "fixture"


@pytest.mark.parametrize(
    "changes",
    [
        {"createdAt": MILLISECONDS + 1},
        {"createdAt": str(MILLISECONDS)},
        {"text": "Product Support Specialist (copy)"},
        {"categories": {"location": "Toronto"}},
        {"workplaceType": "onsite"},
        {"applyUrl": "https://example.com/apply"},
        {"hostedUrl": None},
        {"id": "wrong"},
    ],
)
def test_identity_mismatch_never_stages(scenario, changes):
    job, row = scenario
    assert candidate_for(job, BOARDS["pigment"], PAGE, [row | changes]) is None


def test_ambiguous_and_verified_requisition_mismatch(scenario):
    job, row = scenario
    assert candidate_for(job, BOARDS["pigment"], PAGE, [row, row]) is None
    job.requisition_verified = True
    job.employer_requisition_id = "other"
    assert candidate_for(job, BOARDS["pigment"], PAGE, [row]) is None


def test_owner_missing_prevents_feed_request(scenario):
    job, _ = scenario
    calls = []

    def get(url):
        calls.append(url)
        return '<a href="https://jobs.lever.co/notpigment">Wrong</a>'

    with pytest.raises(QueueError, match="no longer links"):
        lookup(job, get=get)
    assert calls == [BOARDS["pigment"].careers]


def test_public_feed_and_timeout(scenario):
    job, row = scenario
    assert (
        lookup(
            job, get=lambda url: PAGE if url == BOARDS["pigment"].careers else json.dumps([row])
        )["status"]
        == "exact_public_candidate"
    )
    calls = []

    def get(url):
        calls.append(url)
        if len(calls) == 1:
            return PAGE
        raise requests.ReadTimeout()

    assert lookup(job, get=get)["status"] == "provider_unavailable"
    assert len(calls) == 2


def test_copy_suffix_is_not_silently_removed(scenario):
    job, row = scenario
    job.title += " (copy)"
    assert candidate_for(job, BOARDS["pigment"], PAGE, [row]) is None
