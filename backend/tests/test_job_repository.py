from contextlib import closing
from datetime import UTC, datetime

from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.storage.database import open_database
from hiringcafe_autoapply.storage.job_repository import JobRepository


def test_aliases_persist_and_closed_job_retains_provenance(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    old = datetime(2026, 1, 1, tzinfo=UTC)
    newer = datetime(2026, 1, 2, tzinfo=UTC)
    with closing(open_database(path)) as connection:
        repository = JobRepository(connection)
        repository.upsert(
            Job(
                hiringcafe_id="original",
                employer="Example Employer",
                discovery_source="public",
                discovered_at=old,
                description="Full description",
                employer_requisition_id="42",
                requisition_verified=True,
                availability="open",
            ),
            "software",
        )
        repository.upsert(
            Job(
                hiringcafe_id="alias",
                employer="example employer",
                discovery_source="saved_job",
                discovered_at=newer,
                employer_requisition_id="42",
                requisition_verified=True,
                availability="closed",
                last_verified_at=newer,
            ),
            "saved",
        )
        repository.upsert(
            Job(hiringcafe_id="alias", discovery_source="public", availability="open"), "software"
        )
    with closing(open_database(path)) as connection:
        repository = JobRepository(connection)
        assert len(repository.list_jobs()) == 1
        job = repository.get("alias")
        assert job.availability == "closed"
        assert job.description == "Full description"
        assert job.discovered_at == old
        assert job.last_verified_at == newer
        assert len(repository.export()[0]["discoveries"]) == 3


def test_canonical_url_can_bridge_two_existing_rows(tmp_path):
    with closing(open_database(tmp_path / "jobs.db")) as connection:
        repository = JobRepository(connection)
        repository.upsert(Job(hiringcafe_id="a", discovery_source="public"), "first")
        repository.upsert(
            Job(
                hiringcafe_id="b",
                discovery_source="public",
                canonical_application_url="https://example.invalid/jobs/1#form",
            ),
            "second",
        )
        repository.upsert(
            Job(
                hiringcafe_id="a",
                discovery_source="saved_job",
                canonical_application_url="https://example.invalid/jobs/1",
            ),
            "saved",
        )
        assert len(repository.list_jobs()) == 1
        assert repository.get("a") == repository.get("b")
        assert len(repository.export()[0]["discoveries"]) == 3
