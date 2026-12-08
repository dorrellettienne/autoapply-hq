from datetime import date

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.models.job import Job


def test_direct_shape_and_salary():
    job = Job.model_validate(
        {
            "id": "x",
            "company": "Example",
            "discovery_source": "public",
            "compensation": {
                "minimum": "£29,000",
                "maximum": "£31.5k",
                "currency": "GBP",
                "frequency": "Yearly",
            },
            "datePosted": "2026-11-28",
        }
    )
    assert (job.salary_minimum, job.salary_maximum) == (29000, 31500)
    assert job.salary_frequency == "yearly"
    assert job.posted_at == date(2026, 11, 28)


def test_missing_posting_date_stays_unknown():
    job = Job(hiringcafe_id="x", discovery_source="saved_job")
    assert job.posted_at is None
    assert job.last_verified_at is None
    assert job.discovered_at is not None


@pytest.mark.parametrize(
    "fields",
    [
        {"id": ""},
        {"salary_minimum": -1},
        {"salary_minimum": 100, "salary_maximum": 99},
        {"datePosted": "yesterday"},
        {"hiringcafe_url": "https://example.invalid/jobs/a"},
        {"application_url": "https://user:pass@example.invalid/jobs/a"},
    ],
)
def test_invalid_input(fields):
    with pytest.raises(ValidationError):
        Job.model_validate({"id": "x", "discovery_source": "public", **fields})
