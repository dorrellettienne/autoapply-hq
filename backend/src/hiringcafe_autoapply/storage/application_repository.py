"""SQLite records, versions, and events for the local application queue."""

import json
from datetime import UTC, datetime
from sqlite3 import Connection

from ..models.application import Application, State

APPLICATION_SCHEMA = """
    CREATE TABLE IF NOT EXISTS applications (
        id INTEGER PRIMARY KEY,
        hiringcafe_id TEXT NOT NULL UNIQUE,
        record TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS application_keys (
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        PRIMARY KEY (kind, value)
    );
    CREATE TABLE IF NOT EXISTS application_events (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        action TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        detail TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS application_requests (
        id TEXT PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS application_materials (
        application_id INTEGER NOT NULL REFERENCES applications(id),
        version INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (application_id, version)
    );
    CREATE TABLE IF NOT EXISTS application_ats_results (
        application_id INTEGER NOT NULL,
        materials_version INTEGER NOT NULL,
        report_fingerprint TEXT NOT NULL,
        report TEXT NOT NULL,
        PRIMARY KEY (application_id, materials_version, report_fingerprint),
        FOREIGN KEY (application_id, materials_version)
            REFERENCES application_materials(application_id, version)
    );
    CREATE TABLE IF NOT EXISTS application_native_cvs (
        application_id INTEGER NOT NULL REFERENCES applications(id),
        materials_version INTEGER NOT NULL,
        plan TEXT NOT NULL,
        copy_started INTEGER NOT NULL DEFAULT 0,
        document_id TEXT UNIQUE,
        copy TEXT,
        exports_directory TEXT,
        PRIMARY KEY (application_id, materials_version)
    );
    CREATE TABLE IF NOT EXISTS application_quality (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL,
        materials_version INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        result TEXT NOT NULL,
        FOREIGN KEY (application_id, materials_version)
            REFERENCES application_materials(application_id, version)
    );
    CREATE TABLE IF NOT EXISTS application_refinements (
        application_id INTEGER NOT NULL REFERENCES applications(id),
        materials_version INTEGER NOT NULL,
        quality_fingerprint TEXT NOT NULL,
        PRIMARY KEY (application_id, materials_version)
    );
    CREATE TABLE IF NOT EXISTS history_imports (
        fingerprint TEXT PRIMARY KEY, source TEXT NOT NULL, imported_at TEXT NOT NULL,
        coverage TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS history_evidence (
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, locator TEXT NOT NULL,
        fingerprint TEXT NOT NULL, imported_at TEXT NOT NULL, payload TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS history_evidence_location ON history_evidence(source, locator, id);
    CREATE TABLE IF NOT EXISTS recruitment_windows (
        fingerprint TEXT PRIMARY KEY,
        window_start TEXT NOT NULL,
        window_end TEXT NOT NULL,
        coverage TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        counts TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS history_reconciliations (
        id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL REFERENCES applications(id),
        fingerprint TEXT NOT NULL, checked_at TEXT NOT NULL, payload TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS history_reconciliations_application
        ON history_reconciliations(application_id, id);
    CREATE TABLE IF NOT EXISTS history_resolutions (
        application_id INTEGER NOT NULL REFERENCES applications(id),
        fingerprint TEXT NOT NULL, reference TEXT NOT NULL, resolved_at TEXT NOT NULL,
        PRIMARY KEY (application_id, fingerprint)
    );
    CREATE TABLE IF NOT EXISTS application_browser_observations (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        fingerprint TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        payload TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS application_browser_observations_app
        ON application_browser_observations(application_id, id);
    CREATE TABLE IF NOT EXISTS submission_answers (
        id INTEGER PRIMARY KEY,
        scope INTEGER NOT NULL,
        question_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        confirmed_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS submission_approvals (
        id INTEGER PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        fingerprint TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        reference TEXT NOT NULL,
        approved_at TEXT NOT NULL,
        invalidated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS submission_attempts (
        id TEXT PRIMARY KEY,
        application_id INTEGER NOT NULL REFERENCES applications(id),
        approval_id INTEGER NOT NULL REFERENCES submission_approvals(id),
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        action_at TEXT,
        evidence TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS submission_active_attempt
        ON submission_attempts(application_id)
        WHERE state IN ('submission_in_progress', 'submission_unverified', 'confirmed_submitted');
    CREATE TABLE IF NOT EXISTS orchestration_requests (
        request_id TEXT PRIMARY KEY, payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS orchestration_responses (
        response_id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES orchestration_requests,
        status TEXT NOT NULL, payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bridge_operations (
        operation_key TEXT PRIMARY KEY, file_id TEXT
    );
    CREATE TABLE IF NOT EXISTS bridge_policies (
        id INTEGER PRIMARY KEY, payload TEXT NOT NULL, active INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bridge_dispatches (
        id TEXT PRIMARY KEY, request_id TEXT NOT NULL, fence INTEGER NOT NULL,
        sheet_row INTEGER NOT NULL UNIQUE, status TEXT NOT NULL, payload TEXT NOT NULL,
        UNIQUE(request_id, fence)
    );
    CREATE TABLE IF NOT EXISTS retired_native_reservations (
        orchestration_request_id TEXT PRIMARY KEY REFERENCES orchestration_requests,
        source_request_id TEXT NOT NULL REFERENCES application_requests,
        application_id INTEGER NOT NULL REFERENCES applications,
        materials_version INTEGER NOT NULL,
        reservation TEXT NOT NULL,
        retired_at TEXT NOT NULL,
        reason TEXT NOT NULL
    );
"""


class QueueError(Exception):
    """An application decision requiring operator review."""


class ApplicationRepository:
    def __init__(self, connection: Connection, *, employer_scope=None):
        self.db = connection
        self.employer_scope = employer_scope
        if employer_scope is not None:
            connection.create_function("hq_employer_allowed", 1, employer_scope, deterministic=True)

    def get(self, app_id: int) -> Application:
        row = self.db.execute("SELECT record FROM applications WHERE id = ?", (app_id,)).fetchone()
        if not row:
            raise QueueError("Application ID was not found")
        return Application.model_validate_json(row[0])

    def list_applications(self) -> list[Application]:
        return [
            Application.model_validate_json(row[0])
            for row in self.db.execute("SELECT record FROM applications ORDER BY id")
        ]

    def matching_ids(self, keys: list[tuple[str, str]]) -> set[int]:
        return {
            row[0]
            for key in keys
            for row in self.db.execute(
                "SELECT application_id FROM application_keys WHERE kind = ? AND value = ?", key
            )
        }

    def reserve_keys(self, app_id: int, keys: list[tuple[str, str]]) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO application_keys (kind, value, application_id) VALUES (?, ?, ?)",
            [(kind, value, app_id) for kind, value in keys],
        )

    def create(self, vacancy: str, state: State, candidate_fingerprint: str | None) -> Application:
        app_id = self.db.execute(
            "INSERT INTO applications(hiringcafe_id, record) VALUES (?, '')", (vacancy,)
        ).lastrowid
        app = Application(
            id=app_id,
            hiringcafe_id=vacancy,
            state=state,
            candidate_fingerprint=candidate_fingerprint,
        )
        self.save(app)
        self.event(
            app.id, "added", {"state": state, "candidate_fingerprint": candidate_fingerprint}
        )
        return app

    def save(self, app: Application) -> None:
        self.db.execute(
            "UPDATE applications SET record = ? WHERE id = ?", (app.model_dump_json(), app.id)
        )

    def event(self, app_id: int, action: str, detail: dict) -> None:
        self.db.execute(
            "INSERT INTO application_events(application_id, action, recorded_at, detail) "
            "VALUES (?, ?, ?, ?)",
            (app_id, action, datetime.now(UTC).isoformat(), json.dumps(detail)),
        )

    def history(self, app_id: int) -> list[dict]:
        self.get(app_id)
        return [
            {"event_id": event_id, "action": action, "recorded_at": when, **json.loads(detail)}
            for event_id, action, when, detail in self.db.execute(
                "SELECT id, action, recorded_at, detail FROM application_events "
                "WHERE application_id = ? ORDER BY id",
                (app_id,),
            )
        ]

    def last_event(self, app_id: int) -> tuple[str, dict] | None:
        row = self.db.execute(
            "SELECT action, detail FROM application_events WHERE application_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (app_id,),
        ).fetchone()
        return (row[0], json.loads(row[1])) if row else None
