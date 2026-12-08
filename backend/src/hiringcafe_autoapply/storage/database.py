from pathlib import Path
from sqlite3 import Connection, connect

VACANCY_SCHEMA = """
            CREATE TABLE IF NOT EXISTS vacancies (
                id INTEGER PRIMARY KEY,
                record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vacancy_keys (
                kind TEXT NOT NULL,
                value TEXT NOT NULL,
                vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
                PRIMARY KEY (kind, value)
            );
            CREATE TABLE IF NOT EXISTS discoveries (
                vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
                hiringcafe_id TEXT NOT NULL,
                source TEXT NOT NULL,
                query TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                PRIMARY KEY (vacancy_id, hiringcafe_id, source, query)
            );
            CREATE TABLE IF NOT EXISTS sync_attempts (
                id INTEGER PRIMARY KEY,
                finished_at TEXT NOT NULL,
                report TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vacancy_detail_attempts (
                hiringcafe_id TEXT PRIMARY KEY,
                attempted_at TEXT NOT NULL,
                outcome TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS published_assessments (
                hiringcafe_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                source TEXT NOT NULL,
                query TEXT NOT NULL,
                assessment TEXT NOT NULL,
                PRIMARY KEY (hiringcafe_id, run_id, observed_at, source, query, assessment)
            );
"""


def open_database(
    path: Path, *, schema: str = VACANCY_SCHEMA, concurrent_readers: bool = False
) -> Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = connect(path, timeout=15)
    try:
        if concurrent_readers:
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise RuntimeError("Concurrent application snapshots require WAL journaling")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(schema)
    except Exception:
        connection.close()
        raise
    return connection
