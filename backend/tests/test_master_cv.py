import json
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from hiringcafe_autoapply.cli import main
from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.integrations.google_docs import DOCS_SCOPE, fetch_document, read_master_cv
from hiringcafe_autoapply.integrations.hiringcafe import ProviderError
from hiringcafe_autoapply.models.candidate import CandidateBundle
from hiringcafe_autoapply.services.master_cv import refresh_cv
from hiringcafe_autoapply.storage.candidate_repository import (
    CandidateRepository,
    open_candidate_database,
)


def synthetic_cv(*, summary="Example candidate summary", project=True):
    rows = [
        "Example Candidate",
        "Synthetic engineer | Sample focus",
        "+44 1632 960001 | example@example.invalid",
        "PROFESSIONAL OVERVIEW",
        summary,
        "WORK EXPERIENCE",
        "Engineer | Example Co\tMay 2024 – Present",
        "*Maintain services",
        "*Improved build time",
        "Earlier roles\t2017 – 2024",
        "Associate | Other Example Co",
    ]
    if project:
        rows.extend(["TECHNICAL PROJECTS", "Demo | Local repository", "*Built an example"])
    rows.extend(
        [
            "EDUCATION & CERTIFICATIONS",
            "Bachelor of Science | Example University\t2016",
            "Example Certified Practitioner | 2024",
            "SKILLS",
            "Python\tSQLite",
        ]
    )
    return {
        "documentId": "synthetic-document",
        "tabs": [
            {
                "tabProperties": {"tabId": "synthetic-tab"},
                "documentTab": {
                    "body": {
                        "content": [
                            {
                                "startIndex": i,
                                "paragraph": {
                                    "paragraphStyle": {"bullet": {}} if row.startswith("*") else {},
                                    "elements": [
                                        {"textRun": {"content": row.removeprefix("*") + "\n"}}
                                    ],
                                },
                            }
                            for i, row in enumerate(rows, 1)
                        ]
                    }
                },
            }
        ],
    }


def test_refresh_provenance_idempotency_and_approval(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    mock_read = Mock(return_value=synthetic_cv())
    monkeypatch.setattr("hiringcafe_autoapply.services.master_cv.read_master_cv", mock_read)
    settings = Settings(candidate_database_path=tmp_path / "candidate.sqlite3")
    first = refresh_cv(settings)
    generated = Path(first["proposal_path"])
    bundle = CandidateBundle.model_validate_json(generated.read_text(encoding="utf-8"))
    records = {r.kind: r for r in bundle.records}
    assert set(records) == {
        "profile",
        "employment",
        "education",
        "certification",
        "responsibility",
        "achievement",
        "project",
        "skill",
    }
    assert all(r.verification == "self_reported" for r in bundle.records)
    assert all(r.source.locator.endswith("/synthetic-document/edit") for r in bundle.records)
    assert all(
        any(ref.locator == f"sha256:{first['fingerprint']}" for ref in r.references)
        for r in bundle.records
    )
    role = next(r for r in bundle.records if r.kind == "employment" and r.title == "Engineer")
    assert role.date_text == "May 2024 – Present"
    assert role.started_on is None
    assert records["skill"].proficiency is None
    assert first["review_flags"] and not settings.candidate_database_path.exists()

    replay = refresh_cv(settings)
    assert not replay["generated"]
    assert replay["fingerprint"] == first["fingerprint"]
    assert bundle == CandidateBundle.model_validate_json(generated.read_text(encoding="utf-8"))

    with closing(open_candidate_database(settings.candidate_database_path)) as conn:
        repo = CandidateRepository(conn)
        assert repo.import_records(bundle.records)["inserted"] == len(bundle.records)
        approved = repo.approve("profile", None)
        assert repo.import_records(bundle.records)["unchanged"] == len(bundle.records)
    mock_read.return_value = synthetic_cv(summary="Changed example summary", project=False)
    changed = refresh_cv(settings)
    assert changed["source_changed"] and changed["conflicts"] == 1
    assert changed["missing_previous_ids"] == 2
    refreshed = CandidateBundle.model_validate_json(
        Path(changed["proposal_path"]).read_text(encoding="utf-8")
    )
    repeated = refresh_cv(settings)
    assert not repeated["source_changed"] and repeated["missing_previous_ids"] == 2
    with closing(open_candidate_database(settings.candidate_database_path)) as conn:
        repo = CandidateRepository(conn)
        result = repo.import_records(refreshed.records)
        assert result["inserted"] == 0
        assert result["conflicts"][0]["approved"] is True
        profile, rev, at = repo.entries()["profile"]
        assert (rev, at) == (approved["revision"], approved["approved_at"])
        assert profile.professional_summary == "Example candidate summary"


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "expired or was revoked"),
        (403, "access denied"),
        (404, "unavailable"),
    ],
)
def test_google_docs_errors_are_safe(status, message):
    pytest.importorskip("google_auth_oauthlib")
    session = Mock()
    session.get.return_value.status_code = status
    with pytest.raises(ProviderError, match=message):
        fetch_document(session, "https://example.invalid", timeout=15)


def test_google_docs_does_not_share_the_sheets_token(tmp_path, monkeypatch):
    path = tmp_path / "sheets.json"
    path.write_text("synthetic-sheets-file", encoding="utf-8")
    settings = Settings(
        google_cv_document_id="synthetic-document",
        google_token_file=path,
        google_docs_token_file=path,
    )
    google_session = Mock()
    monkeypatch.setattr(
        "hiringcafe_autoapply.integrations.google_docs.google_session", google_session
    )
    with pytest.raises(ProviderError, match="separate OAuth token files"):
        read_master_cv(settings, authorize=True)
    google_session.assert_not_called()
    assert path.read_text(encoding="utf-8") == "synthetic-sheets-file"


def test_learning_schema_command(capsys):
    assert main(["candidate-learning-schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["required"] == ["version", "programme_id", "records"]
    assert schema["properties"]["records"]["items"]["discriminator"]["propertyName"] == "kind"
    mapping = schema["properties"]["records"]["items"]["discriminator"]["mapping"]
    assert set(mapping) == {
        "learning_programme",
        "learning_session",
        "project",
        "achievement",
        "skill_evidence",
        "skill",
    }
    assert "professional" not in json.dumps(
        schema["$defs"]["LearningSkill"]["properties"]["proficiency"]
    )
    assert DOCS_SCOPE.endswith("/documents.readonly")
