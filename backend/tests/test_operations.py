from sqlite3 import connect

import pytest

from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.services.operations import check_operations
from hiringcafe_autoapply.services.orchestration import read_json


def test_restore_drill_keeps_sources_and_reports_aliases(tmp_path):
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "vacancies.db",
        candidate_database_path=tmp_path / "candidate.db",
        application_database_path=tmp_path / "applications.db",
        google_client_file=tmp_path / "client.json",
        google_token_file=tmp_path / "sheets.json",
        google_docs_token_file=tmp_path / "docs.json",
        bridge_client_file=tmp_path / "bridge-client.json",
        bridge_token_file=tmp_path / "bridge.json",
    )
    paths = (
        settings.database_path,
        settings.candidate_database_path,
        settings.application_database_path,
    )
    for path in paths:
        with connect(path) as database:
            database.execute("CREATE TABLE evidence (id INTEGER PRIMARY KEY)")
            database.execute("INSERT INTO evidence VALUES (1)")
        database.close()
    for path in tmp_path.glob("*.db"):
        assert path.is_file()
    for name in ("client.json", "sheets.json", "docs.json", "bridge-client.json", "bridge.json"):
        (tmp_path / name).touch()
    before = {path: path.read_bytes() for path in paths}
    report = check_operations(settings, restore_drill=True)
    assert report["status"] == "verified"
    assert all(check["restore_verified"] for check in report["databases"].values())
    assert {path: path.read_bytes() for path in paths} == before
    assert not list(tmp_path.glob(".restore-drill-*"))
    aliased = settings.model_copy(update={"google_docs_token_file": settings.google_token_file})
    assert check_operations(aliased)["status"] == "attention_required"


def test_private_handoff_size_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr("hiringcafe_autoapply.services.orchestration.MAX_HANDOFF_BYTES", 5)
    path = tmp_path / "input.json"
    path.write_text('{"value": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="supported size"):
        read_json(path)
