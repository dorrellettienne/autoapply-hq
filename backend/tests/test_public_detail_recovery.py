from contextlib import closing
from datetime import UTC, datetime, timedelta

from hiringcafe_autoapply.integrations.hiringcafe import ProviderError
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.public_detail_recovery import recover
from hiringcafe_autoapply.storage.database import open_database
from hiringcafe_autoapply.storage.job_repository import JobRepository


def seed(repo, keys):
    for key in keys:
        repo.upsert(
            Job(
                hiringcafe_id=key,
                title="Engineer",
                employer="Example",
                discovery_source="public",
                suitability_score=76,
            ),
            "fixture",
        )


def detail(key):
    return {
        "id": key,
        "company": "Example",
        "title": "Engineer",
        "description": "Complete vacancy description",
        "applyUrl": f"https://hiringcafe.com/job/engineer-{key}",
    }


def test_recovery_bounded_and_restart_safe(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        seed(repo, [f"job{i}" for i in range(10)])
        calls = []

        def fetch(key):
            calls.append(key)
            return detail(key)

        stamp = datetime.now(UTC)
        first = recover(repo, tmp_path, fetch=fetch, timestamp=stamp)
        assert first["status"] == "completed"
        assert first["attempted"] == first["enriched"] == 8
        assert first["backlog_after"] == 2
        assert len(repo.list_jobs()) == 10
        assert all(
            j.suitability_score == 76 and j.availability == "unknown" for j in repo.list_jobs()
        )
        second = recover(repo, tmp_path, fetch=fetch, timestamp=stamp + timedelta(minutes=5))
        assert second["status"] == "not_due" and len(calls) == 8
        third = recover(repo, tmp_path, fetch=fetch, timestamp=stamp + timedelta(hours=1))
        assert third["enriched"] == 2 and third["backlog_after"] == 0


def test_rate_limit_stops_and_does_not_mark_closed(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        seed(repo, ["a", "b"])
        calls = []

        def fetch(key):
            calls.append(key)
            raise ProviderError("Public MCP rate limit")

        stamp = datetime.now(UTC)
        first = recover(repo, tmp_path, fetch=fetch, timestamp=stamp)
        assert first["status"] == "provider_blocked"
        assert first["attempted"] == 1 and first["enriched"] == 0
        assert first["backlog_after"] == 2 and len(calls) == 1
        assert (
            recover(repo, tmp_path, fetch=fetch, timestamp=stamp + timedelta(hours=1))["status"]
            == "not_due"
        )
        assert repo.get("a").availability == "unknown"


def test_mismatched_vacancy_not_imported(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        seed(repo, ["a", "b"])
        result = recover(repo, tmp_path, fetch=lambda key: detail("wrong"))
        assert result["enriched"] == 0
        assert {x["status"] for x in result["outcomes"]} == {"rejected"}
        assert result["backlog_after"] == 2
        assert len(repo.list_jobs()) == 2


def test_whitespace_description_is_recovered(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        repo.upsert(
            Job(
                hiringcafe_id="blank",
                title="Engineer",
                employer="Example",
                description="   ",
                hiringcafe_url="https://hiringcafe.com/job/engineer-blank",
                discovery_source="public",
            ),
            "fixture",
        )
        result = recover(repo, tmp_path, fetch=detail)
        assert result["attempted"] == result["enriched"] == 1
        assert result["backlog_after"] == 0
