"""Read-only publisher for the existing private AutoApply HQ 2.0 Site."""

import base64
import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .hq_read import projection
from .hq_transport import send_projection_request
from .windows_credentials import read_generic_credential

_uploaded_documents = set()
_command_lock = threading.Lock()
_latest_projection = None

SITE_URL = "https://autoapply.example.invalid"
AGENT_SECRET_TARGET = "AutoApplyHQV2/HQ_AGENT_SECRET"
SIWC_BEARER_TARGET = "AutoApplyHQV2/SIWC_BYPASS_BEARER"
V2_PUBLISH_CHECK_SECONDS = 5
V2_COMMAND_POLL_SECONDS = 1.0
# Budget generation and transport inside the Site's 90-second freshness window.
# The caller measures this from generation start, not upload completion.
V2_PUBLISH_KEEPALIVE_SECONDS = 30
V2_PUBLISH_RETRY_SECONDS = 30


def projection_signature(settings):
    """Return cheap file metadata for the SQLite stores used by the projection."""
    signature = []
    for database in (
        settings.database_path,
        settings.candidate_database_path,
        settings.application_database_path,
    ):
        path = Path(database)
        for source in (path, Path(str(path) + "-wal")):
            try:
                stat = source.stat()
            except OSError:
                signature.append((str(source), None, None))
            else:
                signature.append((str(source), stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


def projection_due(last_signature, current_signature, last_published_at, now):
    """Publish on a SQLite change or bounded freshness keepalive."""
    return (
        last_signature is None
        or current_signature != last_signature
        or last_published_at is None
        or now - last_published_at >= V2_PUBLISH_KEEPALIVE_SECONDS
    )


def record_heartbeat(
    status,
    error_type=None,
    path=Path("data/hq-agent-v2-heartbeat.json"),
    *,
    http_status=None,
    http_response=None,
):
    """Persist timestamps, exception names, HTTP codes and fixed boolean diagnostics."""
    previous = {}
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    value = {
        "runtime_mode": "v2",
        "last_attempt_at": now,
        "last_success_at": previous.get("last_success_at"),
        "status": status,
    }
    if status in {"accepted", "unchanged"}:
        value["last_success_at"] = now
    if error_type:
        value["error_type"] = error_type
    if status == "error" and type(http_status) is int and 100 <= http_status <= 599:
        value["http_status"] = http_status
        for key in ("response_cf_challenge", "response_is_json", "response_is_cloudflare"):
            flag = (http_response or {}).get(key)
            if type(flag) is bool:
                value[key] = flag
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, separators=(",", ":")) + "\n", encoding="utf-8")
    temporary.replace(path)


def prepare_projection(settings, sample_ids=None):
    """Reuse document registration transport for full and single-application reads."""
    agent_secret = read_generic_credential(AGENT_SECRET_TARGET)
    site_token = read_generic_credential(SIWC_BEARER_TARGET)
    if not agent_secret or not site_token:
        raise ValueError("V2 service credentials are unavailable")
    data = (
        projection(settings) if sample_ids is None else projection(settings, sample_ids=sample_ids)
    )
    for app in data["applications"]:
        cv = app.get("cv")
        if not cv:
            continue
        encoded = cv.pop("pdf_base64", None)
        cv["pdf_sha256"] = None
        if not encoded:
            continue
        digest = hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest()
        key = (app["id"], cv["version"], digest)
        if key not in _uploaded_documents:
            result = send_projection_request(
                SITE_URL,
                {
                    "kind": "document",
                    "application_id": app["id"],
                    "version": cv["version"],
                    "sha256": digest,
                    "base64": encoded,
                },
                agent_secret,
                site_token,
            )
            if result.get("status") != "accepted":
                raise ValueError("Registered PDF transport was not acknowledged")
            _uploaded_documents.add(key)
        cv["pdf_sha256"] = digest
    return data


# Leave headroom under the hosted 1,900,000-byte request and storage cap.
V2_WIRE_TARGET_BYTES = 1_650_000


def wire_bytes(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def site_projection_for_wire(data):
    """Bound hosted payload size while retaining authoritative local details.

    Older descriptions remain in SQLite and the full in-process projection.
    Registered CV PDFs use a separate verified document route, so their duplicate
    text is omitted from the Site payload while the PDF review/download stays available.
    The Site gets all application rows and complete vacancy details for selected,
    in-progress, historical, recent, and fresh vacancies.
    """
    protected_vacancy_ids = {
        app.get("vacancy_id")
        for app in data.get("applications", [])
        if app.get("selected")
        or app.get("stage") != "needs_candidate_input"
        or app.get("submission") != "none"
    }
    result = dict(data)
    result["vacancies"] = [
        (
            vacancy | {"description_gzip": None}
            if vacancy.get("posting_bucket") == "older"
            and vacancy.get("id") not in protected_vacancy_ids
            and vacancy.get("source_id") not in protected_vacancy_ids
            else vacancy
        )
        for vacancy in data.get("vacancies", [])
    ]
    result["applications"] = [
        (
            application | {"cv": application["cv"] | {"text": ""}}
            if (application.get("cv") or {}).get("pdf_sha256")
            else application
        )
        for application in data.get("applications", [])
    ]
    # Keep every application and vacancy row. When the snapshot grows, omit only
    # optional description copies for untouched opportunities, oldest first.
    # The complete description stays in SQLite and in the local projection.
    size = wire_bytes({"kind": "exchange", "projection": result})
    if size > V2_WIRE_TARGET_BYTES:
        active_ids = {
            app.get("vacancy_id")
            for app in result["applications"]
            if app.get("selected")
            or app.get("submission") != "none"
            or app.get("stage") not in {"needs_candidate_input", "closed"}
            or app.get("cv")
        }
        candidates = [
            (index, row)
            for index, row in enumerate(result["vacancies"])
            if row.get("description_gzip")
            and row.get("id") not in active_ids
            and row.get("source_id") not in active_ids
        ]
        bucket_order = {"older": 0, "recent": 1, "fresh": 2}
        candidates.sort(
            key=lambda pair: (
                bucket_order.get(pair[1].get("posting_bucket"), 0),
                str(pair[1].get("posted_at") or ""),
                str(pair[1].get("id")),
            )
        )
        for index, row in candidates:
            if size <= V2_WIRE_TARGET_BYTES:
                break
            size -= wire_bytes(row["description_gzip"]) - wire_bytes(None)
            result["vacancies"][index] = row | {"description_gzip": None}
        if size > 1_890_000:
            raise ValueError("V2 essential projection exceeds hosted byte budget")
    return result


def publish_live_projection(settings, journal=None):
    """The normal full projection retains its existing cadence and transport."""
    global _latest_projection
    agent_secret = read_generic_credential(AGENT_SECRET_TARGET)
    site_token = read_generic_credential(SIWC_BEARER_TARGET)
    if not agent_secret or not site_token:
        return "credentials_unavailable"
    data = prepare_projection(settings)
    wire_projection = site_projection_for_wire(data)
    value = {
        "kind": "exchange" if journal is not None else "read_projection",
        "projection": wire_projection,
    }
    response = send_projection_request(SITE_URL, value, agent_secret, site_token)
    status = response.get("status")
    if status not in {"accepted", "unchanged"}:
        raise ValueError("V2 Site rejected the scoped projection")
    _latest_projection = data
    if journal is not None:
        _process_site_commands(
            settings, journal, response.get("commands", []), data, agent_secret, site_token
        )
        if response.get("commands"):
            # Publish authoritative mutations before the browser re-enables actions.
            publish_live_projection(settings)
        if not response.get("commands"):
            resume_selected_preparation(settings, data)
    return status


def answer_context(settings, identifiers):
    # The normal answer handler revalidates its exact token, fields and worker
    # ownership. Pickup needs scoped identities, not every CV and PDF.
    from .hq_read import read_context, stamp
    from .hq_scope import employer_allowed

    app_rows, vacancy_rows = [], []
    with read_context(settings) as (queue, vacancies, applications):
        for app_id in identifiers:
            vacancy_id = applications.get(app_id)
            if vacancy_id is None:
                continue
            source_id = vacancies[vacancy_id][0]
            job = queue.vacancies.jobs.get(source_id)
            if not job or not employer_allowed(job.employer):
                continue
            app_rows.append({"id": app_id, "vacancy_id": vacancy_id})
            vacancy_rows.append(
                {"id": vacancy_id, "source_id": source_id, "employer": job.employer}
            )
    return {
        "generated_at": stamp(datetime.now(UTC)),
        "applications": app_rows,
        "vacancies": vacancy_rows,
    }


def poll_site_commands(settings, journal):
    """A bounded, read-only pickup; build application state only when work exists."""
    agent_secret = read_generic_credential(AGENT_SECRET_TARGET)
    site_token = read_generic_credential(SIWC_BEARER_TARGET)
    if not agent_secret or not site_token:
        return 0
    response = send_projection_request(SITE_URL, {"kind": "poll"}, agent_secret, site_token)
    if response.get("status") != "accepted":
        raise ValueError("V2 command pickup was not acknowledged")
    commands = response.get("commands", [])
    if not isinstance(commands, list) or len(commands) > 5:
        raise ValueError("Invalid V2 command batch")
    identifiers = {c.get("application_id") for c in commands if isinstance(c, dict)}
    if commands:
        answers_only = all(
            c.get("action") == "local_action"
            and isinstance(c.get("payload", {}).get("values"), dict)
            and c["payload"]["values"].get("action") == "answer"
            for c in commands
        )
        current = (
            answer_context(settings, identifiers)
            if answers_only
            else (
                projection(settings, sample_ids=identifiers)
                if all(type(i) is int and i > 0 for i in identifiers)
                else projection(settings)
            )
        )
    else:
        current = {}
    _process_site_commands(settings, journal, commands, current, agent_secret, site_token)
    if commands and (0 in identifiers):
        publish_live_projection(settings)
    return len(commands)


def command_pickup_loop(settings, stop, journal_path=Path("data/hq-agent-journal.sqlite3")):
    """One consumer inside the existing locked HQ process; no AI or new scheduler."""
    delay = V2_COMMAND_POLL_SECONDS
    with closing(sqlite3.connect(journal_path, timeout=15)) as journal:
        while not stop.is_set():
            try:
                from .hq import v2_publisher_enabled

                if v2_publisher_enabled():
                    with _command_lock:
                        poll_site_commands(settings, journal)
                delay = V2_COMMAND_POLL_SECONDS
            except Exception as exc:
                print("HQ V2 command pickup needs attention: " + type(exc).__name__, flush=True)
                delay = min(30.0, max(5.0, delay) * 2)
            stop.wait(delay)


def resume_after_projection(settings):
    if not _latest_projection or not _command_lock.acquire(blocking=False):
        return
    try:
        resume_selected_preparation(settings, _latest_projection)
    except Exception as exc:
        print("HQ V2 preparation resumption needs attention: " + type(exc).__name__, flush=True)
    finally:
        _command_lock.release()


def command_application_state(settings, app_id):
    if type(app_id) is not int or app_id < 1:
        return None
    data = prepare_projection(settings, sample_ids={app_id})
    app = next((a for a in data["applications"] if a["id"] == app_id), None)
    if not app:
        return None
    vacancy = next(v for v in data["vacancies"] if v["id"] == app["vacancy_id"])
    return {"generated_at": data["generated_at"], "application": app, "vacancy": vacancy}


def resume_selected_preparation(settings, data):
    """Resume selected work after prerequisite changes on the existing locked HQ tick."""
    from ..storage.application_repository import QueueError
    from .hq import prepare

    for app in data["applications"]:
        if (
            app.get("selected")
            and app.get("policy_allows")
            and app.get("stage") == "awaiting_preparation"
            and app.get("submission") == "none"
            and not any(app.get(field) for field in ("questions", "blockers", "preparation", "cv"))
        ):
            try:
                prepare(settings, app["id"])
            except (QueueError, ValueError):
                # Revalidation may find a prerequisite changed since projection.
                continue
            break


def _post_result(identifier, status, result, agent_secret, site_token):
    response = send_projection_request(
        SITE_URL,
        {
            "kind": "result",
            "id": identifier,
            "status": status,
            "result": result,
        },
        agent_secret,
        site_token,
    )
    if response.get("status") != "accepted":
        raise ValueError("V2 command acknowledgement was not accepted")


def rejection_message(error):
    # Only fixed, public validation messages may cross the service boundary.
    message = str(error)
    allowed = {
        "A worker is currently processing this application; refresh after it completes",
        "Application details changed. Review the current version and try again.",
        "Choose a valid answer for the exact current employer question",
        "This answer cannot be saved as a recurring fact",
        "Refresh the employer form before saving answers",
        "Revoke approval before changing the approved answers",
        "Exact reviewed application is no longer current",
        "Current matching candidate approval is required",
        "Command source is stale; refresh the workspace",
    }
    if message in allowed:
        return message + ". Your typed answer is retained."
    return (
        "Application details changed or validation failed. "
        "Your typed answer is retained; review the updated form."
    )


def _process_site_commands(settings, journal, commands, current, agent_secret, site_token):
    from ..storage.application_repository import QueueError
    from .hq_v2_commands import _receipt, dispatch_v2

    journal.execute(
        "CREATE TABLE IF NOT EXISTS hq_v2_commands "
        "(id TEXT PRIMARY KEY,status TEXT NOT NULL,result TEXT NOT NULL)"
    )
    journal.execute("CREATE TABLE IF NOT EXISTS hq_v2_receipts (id TEXT PRIMARY KEY)")

    # A lost Site acknowledgement resends the stored result; the local command is never replayed.
    pending_receipts = journal.execute(
        "SELECT c.id,c.status,c.result FROM hq_v2_commands c LEFT JOIN hq_v2_receipts r "
        "ON r.id=c.id WHERE r.id IS NULL ORDER BY c.rowid LIMIT 100"
    ).fetchall()
    for identifier, status, saved in pending_receipts:
        _post_result(identifier, status, json.loads(saved), agent_secret, site_token)
        with journal:
            journal.execute("INSERT OR IGNORE INTO hq_v2_receipts VALUES (?)", (identifier,))

    for command in commands:
        if not isinstance(command, dict) or not isinstance(command.get("id"), str):
            continue
        identifier = command["id"]
        previous = journal.execute(
            "SELECT status,result FROM hq_v2_commands WHERE id=?", (identifier,)
        ).fetchone()
        if previous:
            status, saved = previous
            result = json.loads(saved)
        else:
            result = {
                "summary": "Execution outcome is uncertain after interruption; inspect history."
            }
            status = "failed"
            with journal:
                journal.execute(
                    "INSERT INTO hq_v2_commands VALUES (?,?,?)",
                    (identifier, status, json.dumps(result, separators=(",", ":"))),
                )
            try:
                raw = dispatch_v2(settings, command, current=current)
                if command.get("action") not in {"local_action", "review", "quality"}:
                    from .local_hq import wake_after_action

                    wake_after_action(settings, command.get("application_id", 0))
                status = "completed"
                result = _receipt(command.get("action", ""), raw if isinstance(raw, dict) else {})
            except (ValueError, QueueError) as exc:
                status = "rejected"
                result = {"summary": rejection_message(exc)}
            except Exception:
                status = "failed"
                result = {
                    "summary": "Backend did not confirm this; inspect history before retrying."
                }
            if status in {"completed", "rejected"}:
                try:
                    state = command_application_state(settings, command.get("application_id"))
                    if state:
                        result["application_state"] = state
                except Exception:
                    # The durable operation/result is retained; normal full sync recovers readback.
                    pass
            with journal:
                journal.execute(
                    "UPDATE hq_v2_commands SET status=?,result=? WHERE id=?",
                    (status, json.dumps(result, separators=(",", ":")), identifier),
                )
        _post_result(identifier, status, result, agent_secret, site_token)
        with journal:
            journal.execute("INSERT OR IGNORE INTO hq_v2_receipts VALUES (?)", (identifier,))
