import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hiringcafe_autoapply.cli import main
from hiringcafe_autoapply.integrations.hiringcafe import JsonHiringCafeProvider
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.models.search import DiscoveryReport
from hiringcafe_autoapply.services.discovery import classify, collect

FIXTURE = Path(__file__).parent / "fixtures" / "hiringcafe_jobs.json"


@pytest.mark.parametrize(
    ("location", "arrangement", "title", "posted", "minimum", "expected"),
    [
        ("London, UK", "hybrid", "Backend Engineer", "2026-11-28T00:00:00Z", None, "priority"),
        ("UK", "remote", "Data Engineer", "2026-11-27T13:00:00Z", 30000, "priority"),
        ("UK", "remote", "Data Engineer", "2026-11-28", 25000, "secondary"),
        ("UK", "remote", "Data Engineer", None, None, "secondary"),
        ("UK", "remote", "Data Engineer", "2026-11-27T11:00:00Z", None, "secondary"),
        ("Manchester, UK", "hybrid", "Backend Engineer", "2026-11-28", None, "excluded"),
        ("London, UK", "onsite", "Backend Engineer", "2026-11-28", None, "excluded"),
        ("Worldwide", "remote", "Data Engineer", "2026-11-28", None, "excluded"),
        ("UK", "remote", "Sales Coordinator", "2026-11-28", None, "excluded"),
    ],
)
def test_classification(location, arrangement, title, posted, minimum, expected):
    job = Job.model_validate(
        {
            "id": "test",
            "discovery_source": "public",
            "location": location,
            "working_arrangement": arrangement,
            "title": title,
            "posted_at": posted,
            "salary_minimum": minimum,
            "currency": "GBP",
            "salary_frequency": "Yearly",
            "minimum_years_experience": 5,
        }
    )
    result = classify(
        job, now=datetime(2026, 11, 28, 12, tzinfo=UTC), timezone=ZoneInfo("Europe/London")
    )
    assert result.processing_status == expected


def test_partial_import_then_json_export(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HIRINGCAFE_DATABASE_PATH", str(tmp_path / "db.sqlite3"))
    assert main(["--input", str(FIXTURE), "discover"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert len(report["jobs"]) == 3
    assert any("full coverage unconfirmed" in entry for entry in report["incomplete"])
    assert any("cybersecurity/uk-remote" in entry for entry in report["incomplete"])
    assert main(["export"]) == 0
    exported = json.loads(capsys.readouterr().out)
    backend = next(job for job in exported if job["hiringcafe_id"] == "synthetic-backend")
    assert backend["salary_minimum"] == "32000"
    assert len(backend["discoveries"]) == 4
    assert main(["--input", str(FIXTURE), "job", "synthetic-backend"]) == 0
    assert json.loads(capsys.readouterr().out)["description"].startswith("Build")


def test_offline_status_and_saved_lists(capsys):
    assert main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["live"] == "unavailable"
    assert main(["--input", str(FIXTURE), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["provider"] == "json"
    assert main(["--input", str(FIXTURE), "saved-searches"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert main(["--input", str(FIXTURE), "saved-jobs"]) == 0
    assert len(json.loads(capsys.readouterr().out)["jobs"]) == 1


def test_bad_rows_and_cursor_cycle_preserve_valid_rows(tmp_path):
    path = tmp_path / "bundle.json"
    path.write_text(
        json.dumps(
            {
                "platform": "hiringcafe",
                "version": 1,
                "pages": [
                    {
                        "source": "saved_job",
                        "query": "saved",
                        "next_cursor": "again",
                        "jobs": [None, {}, {"id": "one"}],
                    },
                    {
                        "source": "saved_job",
                        "query": "saved",
                        "cursor": "again",
                        "next_cursor": "again",
                        "jobs": [{"id": "two"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    report = DiscoveryReport(counts={}, incomplete=[])
    jobs = list(collect(JsonHiringCafeProvider(path), "saved_job", "saved", report))
    assert [job.hiringcafe_id for job in jobs] == ["one", "two"]
    assert report.invalid_rows == 2
    assert any("repeated cursor" in entry for entry in report.incomplete)
