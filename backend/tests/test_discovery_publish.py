import json

import pytest

from hiringcafe_autoapply.models.handoff import HandoffBundle, SyncReport
from hiringcafe_autoapply.services.discovery_publish import prepare
from hiringcafe_autoapply.services.sync import queue_bundle
from hiringcafe_autoapply.storage.application_repository import QueueError


def sample():
    return {
        "run_id": "fixture",
        "run_timestamp": "2026-12-01T12:00:00+00:00",
        "searches": [
            {
                "discovery_source": "public",
                "query": "qa/london-hybrid",
                "status": "partial",
                "matches": 1,
            }
        ],
        "observations": [
            {
                "discovery_source": "public",
                "query": "qa/london-hybrid",
                "job": {
                    "hiringcafe_id": "fixture",
                    "employer": "Example",
                    "title": "QA Engineer",
                    "description": "Python test automation",
                    "suitability_score": 78,
                    "skills_gaps": ["Commercial experience"],
                },
            }
        ],
    }


def test_publisher_round_trip_and_coverage():
    data = sample()
    data["observations"] *= 2
    bundle, plan = prepare(data)
    assert plan["observation_count"] == 1
    assert plan["distinct_vacancy_count"] == 1
    assert plan["status"] == "prepared_not_published"
    parsed = queue_bundle([plan["headers"], *plan["rows"]], SyncReport(source="google_sheets"))
    expected = HandoffBundle.model_validate(bundle)
    assert parsed == expected
    searches = expected.runs[0].coverage.searches
    assert len(searches) == 23
    assert sum(s.status == "not_run" for s in searches) == 22
    assert json.loads(plan["rows"][0][7])["job"]["suitability_score"] == 78


def test_publisher_refuses_false_coverage_and_conflicts():
    data = sample()
    data["searches"][0]["status"] = "not_run"
    with pytest.raises(QueueError, match="conflicts"):
        prepare(data)
    data = sample()
    other = dict(data["observations"][0])
    other["job"] = other["job"] | {"suitability_score": 90}
    data["observations"].append(other)
    with pytest.raises(QueueError, match="Conflicting"):
        prepare(data)


def test_publisher_zero_manifest_and_mismatch_downgrade():
    data = sample()
    data["observations"] = []
    data["searches"][0].update(status="complete", matches=3)
    bundle, plan = prepare(data)
    assert len(plan["rows"]) == 1
    assert bundle["runs"][0]["coverage"]["searches"][0]["status"] == "partial"
    assert bundle["runs"][0]["coverage"]["verification_limitations"]


def test_hiringcafe_and_employer_urls_remain_separate_through_intake_and_repeat_updates():
    from hiringcafe_autoapply.models.handoff import HandoffRun, VacancyObservation
    from hiringcafe_autoapply.models.job import Job
    from hiringcafe_autoapply.services.sync import verified_job
    from hiringcafe_autoapply.storage.job_repository import merge_sync_records

    board = "https://hiringcafe.com/job/example-x?utm_source=chatgpt"
    employer = "https://example.bamboohr.com/careers/42"
    connector = Job(
        id="x", applyUrl=board, application_url=employer, discovery_source="public"
    )
    assert str(connector.hiringcafe_url) == board
    assert str(connector.application_url) == employer
    source_only = Job(id="x", applyUrl=board, discovery_source="public")
    assert str(source_only.hiringcafe_url) == board
    assert source_only.application_url is None
    run = HandoffRun(
        run_id="synthetic-link-intake", run_timestamp="2026-12-03T12:00:00Z",
        coverage={"vacancy_count": 1, "searches": [], "verification_limitations": []},
        vacancies=[],
    )
    observation = VacancyObservation(
        discovery_source="public", query="data/uk-remote", verified_fields=[],
        job={"hiringcafe_id": "x", "hiringcafe_url": board, "canonical_application_url": employer},
    )
    incoming, verified = verified_job(observation, run)
    assert not verified
    assert incoming.canonical_application_url is None
    assert str(incoming.application_url) == employer
    repeated, fields = verified_job(
        observation.model_copy(update={"job": {"hiringcafe_id": "x", "application_url": board}}),
        run,
    )
    merged = merge_sync_records(incoming, repeated, fields)
    assert str(merged.hiringcafe_url) == board
    assert str(merged.application_url) == employer
