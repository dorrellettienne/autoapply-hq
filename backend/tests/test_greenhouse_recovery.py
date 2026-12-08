from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services import greenhouse_recovery as gh
from hiringcafe_autoapply.services.application_browser import vacancy_identity
from hiringcafe_autoapply.storage.application_repository import QueueError

STAMP = datetime(2026, 11, 20, 19, 23, 31, tzinfo=UTC)
BOARD = gh.BOARDS["allego"]
URL = gh.posting_url(BOARD, BOARD.anchor_posting)


@pytest.fixture
def sample():
    job = Job(
        hiringcafe_id="fixture",
        discovery_source="public",
        employer="Allego",
        title="Junior Support Engineer",
        location="Newcastle upon Tyne or United Kingdom",
        working_arrangement="remote",
        posted_at=STAMP,
    )
    row = {
        "id": BOARD.anchor_posting,
        "title": job.title,
        "company_name": "Allego",
        "location": {"name": "Newcastle, UK - Remote"},
        "first_published": STAMP.isoformat(),
        "updated_at": STAMP.isoformat(),
        "absolute_url": URL,
        "requisition_id": "52",
    }
    return job, row


def test_exact_live_board_candidate(sample):
    job, row = sample
    result = gh.candidate_for(job, BOARD, job, {"jobs": [row]})
    assert str(result.url) == URL


@pytest.mark.parametrize(
    "change",
    [
        {"first_published": None},
        {"first_published": (STAMP + timedelta(days=1)).isoformat()},
        {"location": {"name": "London, Ontario - Remote"}},
        {"location": {"name": "Newcastle, UK"}},
    ],
)
def test_missing_or_mismatched_identity(sample, change):
    job, row = sample
    assert gh.candidate_for(job, BOARD, job, {"jobs": [row | change]}) is None


def test_verified_requisition_mismatch(sample):
    job, row = sample
    job.requisition_verified = True
    job.employer_requisition_id = "other"
    assert gh.candidate_for(job, BOARD, job, {"jobs": [row]}) is None


def test_ambiguous_and_unverified_anchor(sample):
    job, row = sample
    with pytest.raises(QueueError, match="does not confirm"):
        gh.candidate_for(job, BOARD, job, {"jobs": [row, row]})
    with pytest.raises(QueueError, match="does not confirm"):
        gh.candidate_for(job, BOARD, job, {"jobs": [row | {"company_name": "Other"}]})
    with pytest.raises(QueueError, match="does not confirm"):
        gh.candidate_for(job, BOARD, job, {"jobs": [row | {"absolute_url": "https://example.com"}]})


def test_anchor_must_be_current_and_exact(sample, monkeypatch):
    job, _ = sample
    queue = SimpleNamespace(
        repo=SimpleNamespace(get=lambda _: None), view=lambda _: {"vacancy": job}
    )
    obs = dict(
        observed_at=STAMP.isoformat(),
        vacancy_fingerprint=vacancy_identity(job),
        hiringcafe_id=job.hiringcafe_id,
        destination=URL,
        platform="greenhouse",
        availability="open",
        form_accessible=True,
        title_matches=True,
        employer_matches=True,
    )
    monkeypatch.setattr(gh, "latest_observation", lambda *_: obs)
    assert gh.verify_anchor(queue, BOARD, STAMP) == job
    with pytest.raises(QueueError, match="stale"):
        gh.verify_anchor(queue, BOARD, STAMP + timedelta(days=2))
    obs["employer_matches"] = False
    with pytest.raises(QueueError, match="stale"):
        gh.verify_anchor(queue, BOARD, STAMP)


def test_verified_plc_board_with_city_only_anchor(sample):
    job, row = sample
    board = gh.Board("Example plc", "example", 1, row["id"])
    job.employer, job.location = board.employer, "London, England, United Kingdom"
    job.working_arrangement = "hybrid"
    row = row | {
        "company_name": "Example",
        "location": {"name": "London"},
        "absolute_url": gh.posting_url(board, row["id"]),
    }
    assert gh.candidate_for(job, board, job, {"jobs": [row]})
    assert not gh.board_brand_matches(gh.Board("Example plc", "other", 1, 2), "Example")
    assert gh.candidate_for(job, board, job, {"jobs": [row | {"first_published": None}]}) is None
