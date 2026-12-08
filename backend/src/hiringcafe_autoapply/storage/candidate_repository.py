"""Transactional candidate storage with immutable provenance revisions."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection

from pydantic import TypeAdapter

from ..models.candidate import CandidateRecord, Contribution, Project, Session, validate_catalog
from .database import open_database

CANDIDATE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS candidate_revisions (
        record_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (record_id, revision)
    );
    CREATE TABLE IF NOT EXISTS candidate_records (
        id TEXT PRIMARY KEY,
        revision TEXT NOT NULL,
        approved_at TEXT,
        FOREIGN KEY (id, revision) REFERENCES candidate_revisions(record_id, revision)
    );
"""
ADAPTER = TypeAdapter(CandidateRecord)
TRUST = {"unknown": 0, "inferred": 1, "self_reported": 2, "verified": 3}
PROVENANCE = {"source", "verification", "updated_at", "references"}
PROGRESS = {"planned": 0, "in_progress": 1, "completed": 2}


def open_candidate_database(path: Path) -> Connection:
    return open_database(path, schema=CANDIDATE_SCHEMA)


def should_replace(previous: CandidateRecord, incoming: CandidateRecord) -> bool:
    old, new = TRUST[previous.verification], TRUST[incoming.verification]
    if isinstance(previous, Session) and isinstance(incoming, Session):
        if (
            incoming.source == previous.source
            and incoming.verification in {"verified", "self_reported"}
            and incoming.updated_at > previous.updated_at
            and new >= old
            and incoming.programme_id == previous.programme_id
            and incoming.title == previous.title
            and PROGRESS[incoming.status] > PROGRESS[previous.status]
        ):
            return True
    if previous.model_dump(exclude=PROVENANCE) != incoming.model_dump(exclude=PROVENANCE):
        return False
    return new > old or (new == old and incoming.updated_at > previous.updated_at)


class CandidateRepository:
    def __init__(self, connection: Connection):
        self.connection = connection

    def entries(self) -> dict[str, tuple[CandidateRecord, str, str | None]]:
        rows = self.connection.execute("""
            SELECT c.id, r.payload, c.revision, c.approved_at
            FROM candidate_records c JOIN candidate_revisions r
                ON r.record_id = c.id AND r.revision = c.revision
            ORDER BY c.id
        """)
        return {
            key: (ADAPTER.validate_json(payload), rev, approved)
            for key, payload, rev, approved in rows
        }

    def revisions(self, record_id: str) -> list[dict]:
        rows = self.connection.execute(
            """
            SELECT revision, payload FROM candidate_revisions WHERE record_id = ? ORDER BY rowid
        """,
            (record_id,),
        )
        return [
            {"revision": revision, "record": ADAPTER.validate_json(payload)}
            for revision, payload in rows
        ]

    def import_records(
        self,
        records: list[CandidateRecord],
        *,
        validate_only: bool = False,
        programme_id: str | None = None,
    ) -> dict:
        report = {"inserted": 0, "updated": 0, "unchanged": 0, "retained": 0, "conflicts": []}
        with self.connection as db:
            db.execute("BEGIN IMMEDIATE")
            entries = self.entries()
            effective = {key: value[0] for key, value in entries.items()}
            inactive = []
            for record in records:
                previous, active_revision, approval = entries.get(record.id, (None, None, None))
                if previous is not None and previous.kind != record.kind:
                    raise ValueError("A candidate record ID cannot change record kind")
                payload = json.dumps(record.model_dump(mode="json"), sort_keys=True)
                revision = hashlib.sha256(payload.encode()).hexdigest()
                added = db.execute(
                    "INSERT OR IGNORE INTO candidate_revisions VALUES (?, ?, ?)",
                    (record.id, revision, payload),
                ).rowcount
                if not added:
                    report["unchanged"] += 1
                    if (
                        previous is not None
                        and revision != active_revision
                        and previous.model_dump(exclude=PROVENANCE)
                        != record.model_dump(exclude=PROVENANCE)
                    ):
                        report["conflicts"].append(
                            {
                                "id": record.id,
                                "active_revision": active_revision,
                                "incoming_revision": revision,
                                "approved": approval is not None,
                            }
                        )
                    continue
                if previous is None or (approval is None and should_replace(previous, record)):
                    db.execute(
                        """
                        INSERT INTO candidate_records(id, revision) VALUES (?, ?)
                        ON CONFLICT(id) DO UPDATE SET revision = excluded.revision
                    """,
                        (record.id, revision),
                    )
                    effective[record.id] = record
                    entries[record.id] = (record, revision, approval)
                    report["inserted" if previous is None else "updated"] += 1
                    continue

                inactive.append(record)
                report["retained"] += 1
                if previous.model_dump(exclude=PROVENANCE) != record.model_dump(exclude=PROVENANCE):
                    report["conflicts"].append(
                        {
                            "id": record.id,
                            "active_revision": active_revision,
                            "incoming_revision": revision,
                            "approved": approval is not None,
                        }
                    )

            validate_catalog(effective)
            if programme_id is not None and (
                programme_id not in effective
                or effective[programme_id].kind != "learning_programme"
            ):
                raise ValueError("Learning handoff programme is absent")
            if programme_id is not None and any(
                isinstance(record, Contribution)
                and not isinstance(effective.get(record.parent_id), Project)
                for record in records
            ):
                raise ValueError("Learning achievement must link to a project")
            for alternative in inactive:
                validate_catalog(effective | {alternative.id: alternative})
            if validate_only:
                db.rollback()
        return report

    def approve(self, record_id: str, revision: str | None) -> dict:
        with self.connection as db:
            db.execute("BEGIN IMMEDIATE")
            entries = self.entries()
            if record_id not in entries:
                raise ValueError("Candidate record was not found")
            active, current, approved_at = entries[record_id]
            if revision is None or revision == current:
                revision, selected = current, active
            else:
                row = db.execute(
                    """
                    SELECT payload FROM candidate_revisions WHERE record_id = ? AND revision = ?
                """,
                    (record_id, revision),
                ).fetchone()
                if row is None:
                    raise ValueError("Candidate revision was not found")
                selected = ADAPTER.validate_json(row[0])
            if selected.verification in {"unknown", "inferred"}:
                raise ValueError("Approval requires a self-reported or verified record")
            validate_catalog(
                {key: item[0] for key, item in entries.items()} | {record_id: selected}
            )
            timestamp = (
                approved_at
                if revision == current and approved_at
                else datetime.now(UTC).isoformat()
            )
            db.execute(
                "UPDATE candidate_records SET revision = ?, approved_at = ? WHERE id = ?",
                (revision, timestamp, record_id),
            )
        return {"id": record_id, "revision": revision, "approved_at": timestamp}
