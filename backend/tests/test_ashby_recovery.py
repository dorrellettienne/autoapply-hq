import json
from datetime import datetime

import pytest

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.ashby_recovery import BOARDS, candidate_for, lookup
from hiringcafe_autoapply.storage.application_repository import QueueError

IDENTIFIER = "a87fd124-74e3-4bb0-b560-f4946e6f78ad"
BASE = f"https://jobs.ashbyhq.com/nous/{IDENTIFIER}"
PAGE = f'<p>A proper office in London</p><a href="{BASE}">Role</a>'
STAMP = "2026-10-22T16:44:36.199+00:00"


@pytest.fixture
def scenario():
    job = Job(
        hiringcafe_id="fixture",
        discovery_source="public",
        employer="Nous",
        title="Operations & Automation Associate",
        location="London, United Kingdom",
        working_arrangement="hybrid",
        posted_at=datetime.fromisoformat(STAMP),
    )
    row = dict(
        id=IDENTIFIER,
        title=job.title,
        isListed=True,
        location="Nous HQ",
        workplaceType="Hybrid",
        publishedAt=STAMP,
        jobUrl=BASE,
        applyUrl=BASE + "/application",
    )
    return job, row


def test_exact_match_with_grounded_hq_alias(scenario):
    job, row = scenario
    found = candidate_for(job, BOARDS["nous"], PAGE, {"jobs": [row]})
    assert str(found.url) == BASE + "/application"
    assert found.hiringcafe_id == job.hiringcafe_id


@pytest.mark.parametrize(
    "changes",
    [
        {"publishedAt": "2026-10-23T16:44:36.199+00:00"},
        {"location": "Paris"},
        {"workplaceType": "Onsite"},
        {"isListed": False},
        {"title": "Other role"},
        {"applyUrl": "https://example.com/application"},
        {"jobUrl": None},
        {"id": "not-a-uuid"},
    ],
)
def test_mismatch_never_produces_destination(scenario, changes):
    job, row = scenario
    assert candidate_for(job, BOARDS["nous"], PAGE, {"jobs": [row | changes]}) is None


def test_ambiguity_and_unverified_hq_refused(scenario):
    job, row = scenario
    assert candidate_for(job, BOARDS["nous"], PAGE, {"jobs": [row, row]}) is None
    assert candidate_for(job, BOARDS["nous"], f'<a href="{BASE}">Role</a>', {"jobs": [row]}) is None
    job.requisition_verified = True
    job.employer_requisition_id = "other"
    assert candidate_for(job, BOARDS["nous"], PAGE, {"jobs": [row]}) is None


def test_missing_board_link_prevents_feed_request(scenario):
    job, _ = scenario
    calls = []

    def get(url):
        calls.append(url)
        return '<a href="https://jobs.ashbyhq.com/notnous/role">Wrong</a>'

    with pytest.raises(QueueError, match="no longer links"):
        lookup(job, get=get)
    assert calls == [BOARDS["nous"].careers]


def test_lookup_actual_returned_urls_and_unknown_mapping(scenario):
    job, row = scenario
    result = lookup(
        job, get=lambda url: PAGE if url == BOARDS["nous"].careers else json.dumps({"jobs": [row]})
    )
    assert result["status"] == "exact_public_candidate"
    job.employer = "Not registered"
    assert (
        lookup(job, get=lambda _: pytest.fail("unexpected network"))["status"]
        == "board_not_registered"
    )


def test_embedded_feed_requires_exact_official_script(scenario):
    job, row = scenario
    job.employer = "Abound"
    base = BASE.replace("/nous/", "/abound/")
    row = row | {"location": "London", "jobUrl": base, "applyUrl": base + "/application"}
    page = """<script>const r = await fetch('https://api.ashbyhq.com/posting-api/job-board/abound?includeCompensation=true');</script>"""
    assert candidate_for(job, BOARDS["abound"], page, {"jobs": [row]}) is not None
    for wrong in (
        page.replace("/abound?", "/other?"),
        page.replace("<script>", "<p>").replace("</script>", "</p>"),
    ):
        with pytest.raises(QueueError, match="no longer links"):
            candidate_for(job, BOARDS["abound"], wrong, {"jobs": [row]})


def test_explicit_uk_remote_only(scenario):
    job, row = scenario
    job.employer = "Immersive Labs"
    job.location = "United Kingdom"
    job.working_arrangement = "remote"
    base = BASE.replace("/nous/", "/immersivelabs/")
    page = '<a href="https://jobs.ashbyhq.com/immersivelabs">Jobs</a>'
    row = row | {
        "location": "Remote - UK",
        "workplaceType": "Remote",
        "jobUrl": base,
        "applyUrl": base + "/application",
    }
    assert candidate_for(job, BOARDS["immersive labs"], page, {"jobs": [row]}) is not None
    for loc in ("Europe", "United States", "Remote", "United Kingdom or United States"):
        assert (
            candidate_for(job, BOARDS["immersive labs"], page, {"jobs": [row | {"location": loc}]})
            is None
        )
    assert (
        candidate_for(
            job, BOARDS["immersive labs"], page, {"jobs": [row | {"workplaceType": "Hybrid"}]}
        )
        is None
    )
