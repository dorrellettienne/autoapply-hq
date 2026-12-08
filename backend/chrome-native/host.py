"""One-shot local Chrome host: verified packet reads and explicit metadata drafts."""

import hashlib
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
from contextlib import closing
from datetime import UTC
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
ORIGIN = "chrome-extension://oekfjnojjgecaaakfkflmmgfdpcgdhna/"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


class Refused(Exception):
    pass


def cv_basename():
    """Read the locally configured, non-versioned employer-facing filename."""
    try:
        name = (ROOT / "data/browser-assistant/cv-name.txt").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise Refused("Configure the private CV filename before attaching or exporting.") from exc
    if not re.fullmatch(r"[\w .'-]{1,100}", name) or name in {".", ".."} or name.endswith("."):
        raise Refused("Invalid private CV filename.")
    return name


def canonical_url(value):
    if not isinstance(value, str) or len(value) > 500:
        raise Refused("Invalid application URL.")
    p = urlsplit(value)
    if (
        p.scheme != "https"
        or not p.hostname
        or p.username
        or p.password
        or p.port not in (None, 443)
    ):
        raise Refused("Open the exact approved HTTPS application URL.")
    # Do not discard query strings or fragments: they may identify different vacancies.
    return value


def cli(*args):
    env = os.environ.copy()
    env.update(HIRINGCAFE_DRY_RUN="true", HIRINGCAFE_ENVIRONMENT="development")
    result = subprocess.run(
        [str(PYTHON), "-m", "hiringcafe_autoapply.cli", *map(str, args)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=25,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise Refused("Local review failed. Recheck AutoApply in ChatGPT.")
    return json.loads(result.stdout)


def active_snapshot(url):
    db = (ROOT / "data" / "applications.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db, uri=True, timeout=5)) as c:
        rows = c.execute(
            "SELECT a.application_id,a.fingerprint,a.snapshot,t.id "
            "FROM submission_approvals a JOIN submission_attempts t "
            "ON t.approval_id=a.id AND t.application_id=a.application_id "
            "WHERE a.invalidated_at IS NULL AND t.state='submission_in_progress'"
        ).fetchall()
    matches = []
    for app_id, digest, raw, attempt in rows:
        s = json.loads(raw)
        if s.get("destination") == url and s.get("submission_mode") == "manual":
            matches.append((app_id, digest, s, attempt))
    if len(matches) != 1:
        raise Refused(
            "No unique active, approved manual attempt for this URL. "
            "Start a handoff in AutoApply first. Submitted applications are excluded."
        )
    return matches[0]


def packet(message):
    if set(message) != {"action", "url"} or message["action"] != "packet":
        raise Refused("Unsupported request.")
    url = canonical_url(message["url"])
    app_id, digest, approved, attempt = active_snapshot(url)
    current = cli("application-submission-review", app_id, "--manual")
    snap = current.get("snapshot", {})
    if current.get("blockers") or current.get("fingerprint") != digest or snap != approved:
        raise Refused("Approved application has changed. Review it again in AutoApply.")
    attempts = current.get("attempts", [])
    if (
        len(
            [
                a
                for a in attempts
                if a.get("attempt_id") == attempt and a.get("state") == "submission_in_progress"
            ]
        )
        != 1
    ):
        raise Refused("Submission attempt is no longer active.")
    app = cli("application-show", app_id).get("application", {})
    if (
        app.get("state") != "submission_in_progress"
        or app.get("approved_version") != snap.get("materials_version")
        or app.get("approved_fingerprint") != snap.get("materials_fingerprint")
    ):
        raise Refused("Application state or approved materials changed.")
    fields = []
    path = None
    pdf_label = None
    pdf_sha256 = None
    for f in snap.get("fields", []):
        value = f.get("value")
        if f.get("type") == "file":
            if f.get("category") != "cv" or not isinstance(value, str):
                continue
            if path is not None:
                raise Refused("Multiple approved CV fields; use manual attachment.")
            path = Path(value).resolve()
            pdf_label = f.get("label")
            expected = (
                ROOT
                / "data"
                / "materials"
                / f"application-{app_id}"
                / f"native-v{snap['materials_version']}"
                / "cv.pdf"
            ).resolve()
            if path != expected or not path.is_file():
                raise Refused("Registered PDF path is invalid.")
            quality = cli(
                "application-quality-show", app_id, "--materials-version", snap["materials_version"]
            )
            if quality.get("fingerprint") != snap.get("quality_fingerprint") or hashlib.sha256(
                path.read_bytes()
            ).hexdigest() != quality.get("export_fingerprints", {}).get("pdf"):
                raise Refused("Registered PDF integrity check failed.")
            pdf_sha256 = quality.get("export_fingerprints", {}).get("pdf")
            continue
        if (
            isinstance(value, str)
            and value
            and f.get("type")
            in {
                "text",
                "email",
                "tel",
                "url",
                "number",
                "textarea",
                "yes-no",
                "select",
                "select-one",
                "combobox",
                "radio",
            }
        ):
            fields.append(
                {
                    k: f.get(k)
                    for k in ("id", "label", "type", "value", "requirement", "category", "choices")
                }
            )
    if not fields or path is None:
        raise Refused("No verified fields or PDF.")
    return {
        "ok": True,
        "application_id": app_id,
        "role": snap["role"],
        "platform": snap.get("platform", "unknown"),
        "employer": snap["employer"],
        "url": url,
        "fields": fields,
        "pdf_path": str(path),
        "pdf_label": pdf_label,
        "pdf_sha256": pdf_sha256,
        "fingerprint": digest,
        "attempt_id": attempt,
    }


def save_report(message):
    """Store an explicitly requested, bounded field-label draft, not evidence or answers."""
    if set(message) != {"action", "url", "report"}:
        raise Refused("Invalid field report request.")
    data = packet({"action": "packet", "url": message["url"]})
    report = message["report"]
    if (
        not isinstance(report, dict)
        or set(report) != {"unmatched", "additional_fields", "truncated"}
        or type(report["truncated"]) is not bool
    ):
        raise Refused("Invalid field report shape.")
    fields = {f["id"]: f for f in data["fields"]}
    unmatched, additional = [], []
    if (
        not isinstance(report["unmatched"], list)
        or len(report["unmatched"]) > 100
        or not isinstance(report["additional_fields"], list)
        or len(report["additional_fields"]) > 100
    ):
        raise Refused("Field report exceeds limits.")

    def short_text(value, limit):
        if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
            raise Refused("Invalid field label or status.")
        return value

    for row in report["unmatched"]:
        if not isinstance(row, dict) or set(row) != {"id", "status"} or row["id"] not in fields:
            raise Refused("Unknown approved field ID.")
        status = short_text(row["status"], 100)
        if not status.startswith(("manual:", "existing ")):
            raise Refused("Unsupported field status.")
        unmatched.append({"id": row["id"], "label": fields[row["id"]]["label"], "status": status})
    for row in report["additional_fields"]:
        if not isinstance(row, dict) or set(row) != {"labels", "type", "required", "choices"}:
            raise Refused("Field report must contain metadata only.")
        if (
            row["type"] not in {"text", "email", "tel", "url", "number", "textarea", "select-one"}
            or type(row["required"]) is not bool
        ):
            raise Refused("Unsupported field metadata.")
        if (
            not isinstance(row["labels"], list)
            or not 1 <= len(row["labels"]) <= 3
            or not isinstance(row["choices"], list)
            or len(row["choices"]) > 50
        ):
            raise Refused("Invalid field metadata limits.")
        additional.append(
            {
                "labels": [short_text(x, 600) for x in row["labels"]],
                "type": row["type"],
                "required": row["required"],
                "choices": [short_text(x, 250) for x in row["choices"]],
            }
        )
    from datetime import datetime
    from uuid import uuid4

    app_id = data["application_id"]
    if type(app_id) is not int or app_id < 1:
        raise Refused("Invalid application ID.")
    stamp = datetime.now(UTC)
    folder = ROOT / "data" / "browser-assistant" / f"application-{app_id}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"field-report-{stamp.strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}.json"
    result = {
        "schema_version": 1,
        "source": "candidate-requested-extension-field-report",
        "trust": "untrusted_page_metadata_review_required",
        "application_id": app_id,
        "url": data["url"],
        "platform": data["platform"],
        "observed_at": stamp.isoformat(),
        "unmatched": unmatched,
        "additional_fields": additional,
        "truncated": report["truncated"],
    }
    with target.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
    return {
        "ok": True,
        "application_id": app_id,
        "report_path": str(target.relative_to(ROOT)),
        "truncated": report["truncated"],
    }


def main():
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    try:
        if len(sys.argv) < 2 or sys.argv[1] != ORIGIN:
            raise Refused("Unrecognised extension origin.")
        head = sys.stdin.buffer.read(4)
        if len(head) != 4:
            return
        size = struct.unpack("<I", head)[0]
        if not 0 < size <= 4096:
            raise Refused("Invalid message length.")
        raw = sys.stdin.buffer.read(size)
        if len(raw) != size:
            raise Refused("Incomplete message.")
        message = json.loads(raw)
        if not isinstance(message, dict):
            raise Refused("Invalid request.")
        result = save_report(message) if message.get("action") == "report" else packet(message)
    except Refused as e:
        result = {"ok": False, "error": str(e)}
    except Exception:
        result = {
            "ok": False,
            "error": "Local bridge could not verify this request. No fields returned.",
        }
    encoded = json.dumps(result, ensure_ascii=True).encode("utf-8")
    if len(encoded) > 900000:
        encoded = b'{"ok":false,"error":"Packet exceeds message limit."}'
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)) + encoded)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
