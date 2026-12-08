import json
from contextlib import closing
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.cli import main
from hiringcafe_autoapply.models.candidate import CandidateBundle
from hiringcafe_autoapply.storage.candidate_repository import (
    CandidateRepository,
    open_candidate_database,
)
from hiringcafe_autoapply.storage.database import open_database

STAMP = "2026-01-01T09:00:00Z"
NEXT_STAMP = "2026-01-02T09:00:00Z"


def fact(kind, record_id, **fields):
    return {
        "id": record_id,
        "kind": kind,
        "source": {"kind": "candidate"},
        "verification": "self_reported",
        "updated_at": STAMP,
        **fields,
    }


def bundle(*facts):
    return CandidateBundle.model_validate({"version": 1, "records": list(facts)})


@pytest.fixture
def repository(tmp_path):
    with closing(open_candidate_database(tmp_path / "candidate.sqlite3")) as connection:
        yield CandidateRepository(connection)


@pytest.fixture
def cli_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HIRINGCAFE_DATABASE_PATH", str(tmp_path / "vacancies.sqlite3"))
    monkeypatch.setenv("HIRINGCAFE_CANDIDATE_DATABASE_PATH", str(tmp_path / "candidate.sqlite3"))
    return tmp_path


@pytest.mark.parametrize(
    "fields",
    [
        {"email": "invalid"},
        {"updated_at": "2026-01-01T09:00:00"},
        {"updated_at": 1767258000},
        {"verification": "verified"},
        {"approved_at": STAMP},
        {"command": "Write-Output unexpected"},
    ],
)
def test_profile_schema_rejects_invalid_or_privileged_fields(fields):
    with pytest.raises(ValidationError):
        bundle(fact("profile", "profile", **fields))


def test_unknown_values_are_not_invented():
    profile, eligibility = bundle(
        fact("profile", "profile", verification="unknown"),
        fact("eligibility", "uk-eligibility", jurisdiction="UK", requires_sponsorship=False),
    ).records
    assert profile.email is None
    assert eligibility.right_to_work is None
    assert eligibility.requires_sponsorship is False
    assert profile.updated_at == datetime(2026, 1, 1, 9, tzinfo=UTC)


def test_idempotency_and_provenance_upgrade(repository):
    original = fact("profile", "profile", full_name="Example Candidate")
    verified = original | {
        "verification": "verified",
        "updated_at": NEXT_STAMP,
        "source": {"kind": "google_docs", "locator": "example-cv#profile"},
        "references": [{"locator": "example-cv#profile", "label": "Profile section"}],
    }
    assert repository.import_records(bundle(original, original).records)["inserted"] == 1
    assert repository.import_records(bundle(verified).records)["updated"] == 1
    assert repository.import_records(bundle(original).records)["unchanged"] == 1
    assert repository.import_records(bundle(verified).records)["unchanged"] == 1
    active, _, approved = repository.entries()["profile"]
    assert active.verification == "verified"
    assert active.references[0].locator == "example-cv#profile"
    assert approved is None
    assert len(repository.revisions("profile")) == 2


def test_conflicting_records_are_atomic_and_reviewable(repository):
    original = fact("profile", "profile", email="example@example.invalid")
    changed = original | {"email": "other@example.invalid"}
    with pytest.raises(ValidationError, match="conflicting records"):
        bundle(original, changed)
    repository.import_records(bundle(original).records)
    report = repository.import_records(bundle(changed).records)
    assert report["retained"] == 1
    assert report["conflicts"][0]["approved"] is False
    assert repository.import_records(bundle(changed).records)["conflicts"] == report["conflicts"]
    assert repository.entries()["profile"][0].email == "example@example.invalid"

    approved = repository.approve("profile", report["conflicts"][0]["incoming_revision"])
    assert approved["approved_at"]
    assert repository.entries()["profile"][0].email == "other@example.invalid"
    assert repository.approve("profile", None) == approved
    stronger = original | {
        "verification": "verified",
        "source": {"kind": "document", "locator": "verified-example"},
    }
    assert repository.import_records(bundle(stronger).records)["conflicts"][0]["approved"] is True
    assert repository.entries()["profile"][0].email == "other@example.invalid"


def test_inferred_statement_stays_inferred_and_cannot_be_approved(repository):
    record = fact("statement", "inferred", verification="inferred", text="Possible skill")
    repository.import_records(bundle(record).records)
    with pytest.raises(ValueError, match="Approval requires"):
        repository.approve("inferred", None)
    assert repository.entries()["inferred"][0].verification == "inferred"


def test_dangling_evidence_rolls_back_entire_import(repository):
    records = bundle(
        fact("profile", "profile"),
        fact("achievement", "bad-reference", parent_id="absent", statement="An example"),
    ).records
    with pytest.raises(ValueError, match="evidence link"):
        repository.import_records(records)
    assert repository.entries() == {}
    assert repository.revisions("profile") == []


@pytest.mark.parametrize(
    ("context", "method", "level", "allowed"),
    [
        ("personal_project", "direct", "demonstrated", True),
        ("personal_project", "direct", "professional", False),
        ("professional_experience", "tutorial", "professional", False),
        ("professional_experience", "ai_generated", "demonstrated", False),
        ("professional_experience", "direct", "professional", True),
        ("academic_learning", "tutorial", "practised", True),
    ],
)
def test_proficiency_depends_on_verified_evidence(repository, context, method, level, allowed):
    provenance = {"verification": "verified", "source": {"kind": "document", "locator": "review"}}
    records = bundle(
        fact("employment", "employment", employer="Example Ltd", title="Engineer", **provenance),
        fact(
            "skill_evidence",
            "evidence",
            context=context,
            method=method,
            description="Reviewed work sample",
            activity_id="employment" if context == "professional_experience" else None,
            **provenance,
        ),
        fact("skill", "python", name="Python", proficiency=level, evidence_ids=["evidence"]),
    ).records
    if allowed:
        assert repository.import_records(records)["inserted"] == 3
    else:
        with pytest.raises(ValueError, match="verified direct evidence"):
            repository.import_records(records)
        assert repository.entries() == {}


def test_learning_progress_import_is_explicit_and_replay_safe(cli_environment, capsys):
    file = cli_environment / "learning.json"
    programme = fact("learning_programme", "lock-in", name="Example Programme", duration_weeks=26)
    planned = fact(
        "learning_session",
        "week-one",
        programme_id="lock-in",
        title="Workshop",
        status="planned",
        relevant_date="2025-12-01",
    )

    def write(record):
        file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "programme_id": "lock-in",
                    "records": [programme, record],
                }
            ),
            encoding="utf-8",
        )

    write(planned)
    assert main(["--input", str(file), "candidate-validate", "--learning"]) == 0
    assert json.loads(capsys.readouterr().out)["inserted"] == 2
    assert main(["candidate-export"]) == 0
    assert json.loads(capsys.readouterr().out)["records"] == []
    assert main(["--input", str(file), "candidate-learning-import"]) == 0
    capsys.readouterr()
    assert main(["candidate-export"]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert (
        next(r for r in exported["records"] if r["kind"] == "learning_session")["status"]
        == "planned"
    )
    write(planned | {"status": "completed", "completed_on": "2026-01-02", "updated_at": NEXT_STAMP})
    assert main(["--input", str(file), "candidate-learning-import"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == 1
    assert main(["--input", str(file), "candidate-learning-import"]) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] == 2


@pytest.mark.parametrize(
    "payload",
    [
        '{"version": 1, "version": 2, "records": []}',
        '{"version": true, "records": []}',
        '{"version": 1, "records": [], "exec": "arbitrary command"}',
    ],
)
def test_malformed_candidate_import_is_safe(cli_environment, capsys, payload):
    path = cli_environment / "invalid.json"
    path.write_text(payload, encoding="utf-8")
    assert main(["--input", str(path), "candidate-import"]) == 1
    assert "arbitrary command" not in capsys.readouterr().out
    assert not (cli_environment / "candidate.sqlite3").exists()


def test_candidate_cli_keeps_the_existing_vacancy_database_separate(cli_environment, capsys):
    import_file = cli_environment / "candidate.json"
    import_file.write_text(
        json.dumps(
            {
                "version": 1,
                "records": [fact("profile", "profile", full_name="Example Candidate")],
            }
        ),
        encoding="utf-8",
    )
    vacancy_database = cli_environment / "vacancies.sqlite3"
    with closing(open_database(vacancy_database)):
        pass
    snapshot = vacancy_database.read_bytes()
    assert main(["--input", str(import_file), "candidate-validate"]) == 0
    assert json.loads(capsys.readouterr().out)["inserted"] == 1
    assert main(["candidate-profile"]) == 0
    assert json.loads(capsys.readouterr().out)["profile"] is None
    assert main(["--input", str(import_file), "candidate-import"]) == 0
    capsys.readouterr()
    assert main(["candidate-profile"]) == 0
    assert json.loads(capsys.readouterr().out)["profile"]["full_name"] == "Example Candidate"
    assert main(["candidate-gaps"]) == 0
    assert "email" in json.loads(capsys.readouterr().out)["missing_profile_fields"]
    assert main(["candidate-evidence", "--id", "profile"]) == 0
    assert len(json.loads(capsys.readouterr().out)[0]["revisions"]) == 1
    assert vacancy_database.read_bytes() == snapshot
