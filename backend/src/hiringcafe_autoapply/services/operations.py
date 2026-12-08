"""Read-only local deployment checks and SQLite backup rehearsal."""

from contextlib import closing
from pathlib import Path
from sqlite3 import Error as DatabaseError
from sqlite3 import connect
from tempfile import TemporaryDirectory


def check_database(connection):
    return connection.execute("PRAGMA quick_check").fetchall() == [("ok",)] and (
        connection.execute("PRAGMA foreign_key_check").fetchone() is None
    )


def check_operations(settings, *, restore_drill=False):
    paths = {
        "vacancies": settings.database_path.resolve(),
        "candidate": settings.candidate_database_path.resolve(),
        "applications": settings.application_database_path.resolve(),
    }
    checks = {"dry_run": settings.dry_run, "separate_databases": len(set(paths.values())) == 3}
    files = {
        name: getattr(settings, name).resolve()
        for name in (
            "google_client_file",
            "google_token_file",
            "google_docs_token_file",
            "bridge_client_file",
            "bridge_token_file",
        )
    }
    checks["separate_oauth_files"] = len(set(files.values())) == len(files)
    checks["oauth_file_presence"] = all(path.is_file() for path in files.values())
    databases = {}
    for label, path in paths.items():
        result = {"integrity": False, "restore_verified": None}
        try:
            with closing(connect(path.as_uri() + "?mode=ro", uri=True)) as source:
                result["integrity"] = check_database(source)
                if restore_drill and result["integrity"]:
                    with TemporaryDirectory(dir=path.parent, prefix=".restore-drill-") as folder:
                        with closing(connect(Path(folder) / "restore.sqlite3")) as target:
                            source.backup(target)
                            result["restore_verified"] = check_database(target)
        except (DatabaseError, OSError):
            if restore_drill:
                result["restore_verified"] = False
        databases[label] = result
    passed = all(checks.values()) and all(
        result["integrity"] and (not restore_drill or result["restore_verified"])
        for result in databases.values()
    )
    return {
        "status": "verified" if passed else "attention_required",
        "checks": checks,
        "databases": databases,
    }
