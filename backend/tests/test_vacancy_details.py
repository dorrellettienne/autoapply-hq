from contextlib import closing
from datetime import UTC, datetime

import pytest

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.vacancy_details import backlog, import_detail, record_attempt
from hiringcafe_autoapply.storage.application_repository import QueueError
from hiringcafe_autoapply.storage.database import open_database
from hiringcafe_autoapply.storage.job_repository import JobRepository


def test_detail_enriches_existing_identity_and_preserves_original_discovery(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        first = datetime(2026, 1, 1, tzinfo=UTC)
        repo.upsert(
            Job(
                hiringcafe_id="a",
                title="Engineer",
                employer="Employer",
                discovery_source="public",
                discovered_at=first,
                suitability_score=76,
            ),
            "test",
        )
        assert len(backlog(repo)) == 1
        entry = {
            "id": "a",
            "company": "Employer",
            "title": "Engineer",
            "description": "Complete description",
            "applyUrl": "https://hiringcafe.com/job/engineer-a",
        }
        with pytest.raises(QueueError, match="does not match"):
            import_detail(repo, entry | {"title": "Different"})
        with pytest.raises(QueueError, match="unavailable"):
            import_detail(repo, entry | {"description": " "})
        with pytest.raises(QueueError, match="already discovered"):
            import_detail(repo, entry | {"id": "new"})
        result = import_detail(repo, entry)
        import_detail(repo, entry)
        assert result.description == entry["description"]
        assert result.discovered_at == first
        assert result.suitability_score == 76
        assert result.discovery_source == "public"
        assert len(repo.list_jobs()) == 1
        assert len(repo.export()[0]["discoveries"]) == 2
        assert not backlog(repo)


def test_unavailable_detail_attempt_rotates_without_marking_vacancy_closed(tmp_path):
    with closing(open_database(tmp_path / "vacancies.db")) as db:
        repo = JobRepository(db)
        for key, score in (("a", 90), ("b", 40)):
            repo.upsert(
                Job(hiringcafe_id=key, discovery_source="public", suitability_score=score), key
            )
        assert [r["hiringcafe_id"] for r in backlog(repo)] == ["a", "b"]
        record_attempt(repo, "a", "unavailable")
        assert [r["hiringcafe_id"] for r in backlog(repo)] == ["b", "a"]
        assert repo.get("a").availability == "unknown"
