import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.application_browser import vacancy_identity
from hiringcafe_autoapply.services.destination_recovery import recovery_identity
from hiringcafe_autoapply.services.employer_board_registry import (
    anchor_for,
    anchored_lookup,
    parse_destination,
    registry,
)
from hiringcafe_autoapply.services.employer_feed_recovery import adapter_for
from hiringcafe_autoapply.storage.application_repository import QueueError

STAMP = datetime(2026, 12, 1, tzinfo=UTC)
ID = "a87fd124-74e3-4bb0-b560-f4946e6f78ad"
URL = f"https://jobs.ashbyhq.com/example/{ID}"


def job():
    return Job(
        hiringcafe_id="test",
        discovery_source="public",
        employer="Example",
        title="Junior Engineer",
        location="London, United Kingdom",
        working_arrangement="hybrid",
        posted_at=STAMP,
        description="Test vacancy",
    )


def observation(j, url=URL + "/application"):
    return {
        "observed_at": STAMP.isoformat(),
        "vacancy_fingerprint": vacancy_identity(j),
        "hiringcafe_id": j.hiringcafe_id,
        "title_matches": True,
        "employer_matches": True,
        "form_accessible": True,
        "availability": "open",
        "authentication": "not_observed",
        "platform": "ashby",
        "destination": url,
        "requisition": "unverified",
    }


def test_strict_provider_url():
    assert parse_destination(URL + "/application") == ("ashby", "example", ID)
    assert parse_destination("https://jobs.lever.co/example/" + ID + "/apply") == (
        "lever",
        "example",
        ID,
    )
    assert parse_destination("https://job-boards.greenhouse.io/example/jobs/12345") == (
        "greenhouse",
        "example",
        "12345",
    )
    for url in (
        URL + "?a=1",
        URL + "/other",
        URL.replace("jobs.ashbyhq.com", "fake.example.com"),
        URL.replace("/example/", "/../"),
        "https://jobs.ashbyhq.com/example/not-a-uuid",
    ):
        assert parse_destination(url) is None


def test_anchor_requires_fresh_positive_identity():
    j = job()
    o = observation(j)
    assert anchor_for(j, 1, o, STAMP).slug == "example"
    assert anchor_for(j, 1, o, STAMP + timedelta(days=2)) is None
    for k, v in [
        ("employer_matches", False),
        ("hiringcafe_id", "other"),
        ("availability", "unknown"),
        ("form_accessible", False),
        ("platform", "lever"),
        ("authentication", "required"),
    ]:
        assert anchor_for(j, 1, o | {k: v}, STAMP) is None


def test_registry_rejects_conflicting_boards(monkeypatch):
    j = job()
    views = [{"vacancy": j, "application": SimpleNamespace(id=i)} for i in (1, 2)]
    q = SimpleNamespace(repo=None, queue=lambda: views)
    obs = {1: observation(j), 2: observation(j, URL.replace("/example/", "/other/"))}
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.employer_board_registry.latest_observation",
        lambda _, i: obs[i],
    )
    anchors, conflicts = registry(q, STAMP)
    assert anchors == {} and conflicts == {"example"}
    assert adapter_for("Example", anchors, conflicts) is None
    obs[2] = observation(j)
    anchors, conflicts = registry(q, STAMP)
    assert adapter_for("Example", anchors, conflicts) == "ashby"


def test_live_anchor_must_still_match():
    j = job()
    a = anchor_for(j, 1, observation(j), STAMP)
    row = dict(
        id=ID,
        title=j.title,
        jobUrl=URL,
        applyUrl=URL + "/application",
        location="London",
        workplaceType="Hybrid",
        isListed=True,
        publishedAt=STAMP.isoformat(),
    )
    calls = []

    def get(url):
        calls.append(url)
        return json.dumps({"jobs": [row]})

    result = anchored_lookup(j, a, get=get)
    assert result["status"] == "exact_public_candidate"
    assert calls == ["https://api.ashbyhq.com/posting-api/job-board/example"]
    with pytest.raises(QueueError, match="does not confirm"):
        anchored_lookup(j, a, get=lambda _: json.dumps({"jobs": [row | {"title": "Other"}]}))


def test_recovery_snapshot_binds_workplace_and_requisition():
    j = job()
    first = recovery_identity(j)
    assert recovery_identity(j.model_copy(update={"working_arrangement": "remote"})) != first
    assert recovery_identity(j.model_copy(update={"employer_requisition_id": "52"})) != first
    assert recovery_identity(j.model_copy(update={"requisition_verified": True})) != first
    assert recovery_identity(j.model_copy(update={"hiringcafe_id": "different"})) != first
