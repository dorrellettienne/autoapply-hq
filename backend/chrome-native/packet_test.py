import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import host

url = "https://jobs.ashbyhq.com/demo/00000000-0000-4000-8000-000000000000/application"
with tempfile.TemporaryDirectory() as d:
    root = Path(d).resolve()
    pdf = root / "data" / "materials" / "application-1" / "native-v1" / "cv.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4 synthetic fixture")
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    snap = {
        "destination": url,
        "submission_mode": "manual",
        "platform": "ashby",
        "materials_version": 1,
        "materials_fingerprint": "fixture-materials",
        "quality_fingerprint": "fixture-quality",
        "role": "Fixture Engineer",
        "employer": "Fixture Employer",
        "fields": [
            {
                "id": "name",
                "label": "Name",
                "type": "text",
                "value": "Fixture Candidate",
                "requirement": "required",
            },
            {"id": "cv", "label": "CV", "type": "file", "value": str(pdf), "category": "cv"},
        ],
    }
    db = root / "data" / "applications.sqlite3"
    with sqlite3.connect(db) as c:
        c.execute(
            "CREATE TABLE submission_approvals(id INTEGER,application_id INTEGER,"
            "fingerprint TEXT,snapshot TEXT,invalidated_at TEXT)"
        )
        c.execute(
            "CREATE TABLE submission_attempts(id TEXT,application_id INTEGER,"
            "approval_id INTEGER,state TEXT)"
        )
        c.execute(
            "INSERT INTO submission_approvals VALUES(1,1,'fixture-digest',?,NULL)",
            (json.dumps(snap),),
        )
        c.execute(
            "INSERT INTO submission_attempts VALUES('fixture-attempt',1,1,'submission_in_progress')"
        )
    c.close()

    def fake_cli(command, *args):
        if command == "application-submission-review":
            return {
                "snapshot": snap,
                "fingerprint": "fixture-digest",
                "blockers": [],
                "attempts": [{"attempt_id": "fixture-attempt", "state": "submission_in_progress"}],
            }
        if command == "application-show":
            return {
                "application": {
                    "state": "submission_in_progress",
                    "approved_version": 1,
                    "approved_fingerprint": "fixture-materials",
                }
            }
        if command == "application-quality-show":
            return {"fingerprint": "fixture-quality", "export_fingerprints": {"pdf": sha}}
        raise AssertionError(command)

    with patch.object(host, "ROOT", root), patch.object(host, "cli", fake_cli):
        r = host.packet({"action": "packet", "url": url})
        assert (
            r["ok"] and r["fields"][0]["value"] == "Fixture Candidate" and r["pdf_path"] == str(pdf)
        )
        print("Synthetic active approval returned only the approved fields and verified PDF path.")
        pdf.write_bytes(b"modified")
        try:
            host.packet({"action": "packet", "url": url})
        except host.Refused as e:
            assert "integrity" in str(e)
        else:
            raise AssertionError("Modified PDF accepted")
        print("Tampered PDF refused.")
        with sqlite3.connect(db) as c:
            c.execute("UPDATE submission_attempts SET state='submitted'")
        c.close()
        try:
            host.packet({"action": "packet", "url": url})
        except host.Refused:
            pass
        else:
            raise AssertionError("Submitted attempt accepted")
        print("Submitted attempt refused.")
print("Synthetic packet tests passed. Live application database untouched.")
