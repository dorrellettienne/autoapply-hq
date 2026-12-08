"""Private outbound Site adapter over the existing AutoApply backend.

No public listener, shell dispatch, employer submission, or automatic write retries.
"""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services.application_catalog import CandidateCatalog, VacancyCatalog
from hiringcafe_autoapply.services.application_cli import read_only
from hiringcafe_autoapply.services.application_queue import ApplicationQueue
from hiringcafe_autoapply.services.bridge import (
    PreparationPolicy,
    effective_policy,
    policy_for,
    set_policy,
)
from hiringcafe_autoapply.services.orchestration import issue_request, runner_lock
from hiringcafe_autoapply.storage.application_repository import ApplicationRepository, QueueError
from hiringcafe_autoapply.storage.candidate_repository import CandidateRepository

ACTIONS = {
    "inspect": "application-show",
    "review": "application-submission-review",
    "quality": "application-quality-show",
    "history": "application-history",
    "priority": "application-priority",
    "approve": "application-submission-approve",
}
ROOT = Path(__file__).resolve().parents[3]
V2_PUBLISH_INTERVAL_SECONDS = 60
V2_PUBLISH_CONFIG = Path("data/hq-agent-v2.json")


def protected(employer):
    """Legacy projection flag; no employer-specific exclusions are active."""
    return False


def run_cli(*args):
    result = subprocess.run(
        [sys.executable, "-m", "hiringcafe_autoapply.cli", *map(str, args)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )
    try:
        value = json.loads(result.stdout)
    except ValueError:
        raise ValueError("Backend returned no valid JSON; inspect the local CLI") from None
    if result.returncode not in (0, 2):
        raise ValueError(value.get("error", "Backend refused this request"))
    return value


def policy_proposal(settings, applications):
    with closing(read_only(settings.application_database_path)) as db:
        row = db.execute("SELECT payload FROM bridge_policies ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    old = PreparationPolicy.model_validate_json(row[0])
    if (
        old.master_document_id != settings.google_cv_document_id
        or old.private_folder_id != settings.bridge_folder_id
    ):
        return None
    ids = sorted(
        app["id"]
        for app in applications
        if not protected(app.get("employer"))
        and app.get("state")
        not in {
            "submitted",
            "submission_unverified",
            "submission_in_progress",
            "withdrawn",
            "closed",
            "approved_for_submission",
        }
    )
    if not ids:
        return None
    value = {
        "application_ids": ids,
        "evidence_ids": old.evidence_ids,
        "master_document_id": old.master_document_id,
        "private_folder_id": old.private_folder_id,
        "expires_at": (
            datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=30)
        ).isoformat(),
    }
    return {
        "fingerprint": fingerprint(value),
        "application_count": len(ids),
        "evidence_count": len(old.evidence_ids),
        "expires_at": value["expires_at"],
        "target_id": ids[0],
        "policy": value,
    }


def activate_policy(settings, payload, command_id):
    proposal = policy_proposal(settings, run_cli("application-queue"))
    if not proposal or payload.get("fingerprint") != proposal["fingerprint"]:
        raise ValueError("Policy scope changed; refresh and review the current proposal")
    policy = PreparationPolicy.model_validate(
        {
            **proposal["policy"],
            "approval_reference": "Explicit AutoApply HQ standing-permission click " + command_id,
        }
    )
    with closing(sqlite3.connect(settings.application_database_path, timeout=15)) as db:
        policy_id = set_policy(ApplicationRepository(db), policy)
    return {
        "status": "active",
        "policy_id": policy_id,
        "applications": len(policy.application_ids),
        "expires_at": policy.expires_at.isoformat(),
        "message": "Private preparation only; final approval still required. Schedules unchanged.",
    }


def snapshot(settings):
    applications = run_cli("application-queue")
    # A metadata projection only. Never transfer candidate records, OAuth files or CV bytes.
    for app in applications:
        app["protected"] = protected(app.get("employer"))
    policy = {"active": False}
    allowed = []
    stamp = datetime.now(UTC)
    with closing(read_only(settings.application_database_path)) as db:
        row = db.execute(
            "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            parsed = effective_policy(ApplicationRepository(db), row)
            policy = {
                "active": (
                    parsed.expires_at > stamp
                    and parsed.master_document_id == settings.google_cv_document_id
                    and parsed.private_folder_id == settings.bridge_folder_id
                ),
                "expires_at": parsed.expires_at.isoformat(),
                "application_count": len(parsed.application_ids),
            }
            if policy["active"]:
                allowed = parsed.application_ids
        from .hq_workflow import workflow_projection

        workflow = workflow_projection(db, applications, allowed, stamp)
    # The existing application records remain unchanged. The new projection
    # carries only decision metadata, no CV bytes, evidence or screening answers.
    return {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "applications": applications,
        "workflow": workflow,
        "policy": policy,
        "dry_run": settings.dry_run,
        "policy_proposal": policy_proposal(settings, applications),
        "backend": "hiringcafe-autoapply",
        "submission_enabled": False,
    }


def prepare(settings, app_id):
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(
                closing(sqlite3.connect(settings.application_database_path, timeout=15))
            )
        )
        repo.db.execute("PRAGMA foreign_keys=ON")
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidate = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidate),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        app = repo.get(app_id)
        view = queue.view(app)
        if protected(view["vacancy"].employer):
            raise ValueError("Employer is excluded by candidate policy")
        if app.materials_version:
            raise ValueError("Materials already exist; inspect them before requesting a revision")
        row = repo.db.execute(
            "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            raise ValueError("No standing preparation policy is active")
        policy = effective_policy(repo, row)
        if (
            app_id not in policy.application_ids
            or policy.expires_at <= datetime.now(UTC)
            or policy.master_document_id != settings.google_cv_document_id
            or policy.private_folder_id != settings.bridge_folder_id
            or any(issue != "vacancy_unknown" for issue in view["issues"])
        ):
            raise ValueError("Current application is outside the existing preparation policy")
        if not (view["vacancy"].description or "").strip():
            raise ValueError("Vacancy description is missing")
        embedded = queue.preparation_request(app_id, policy.evidence_ids, ["cv"], [])
        # Revalidate using the same policy validator as the existing publisher.
        from types import SimpleNamespace

        payload = {"preparation": embedded.model_dump(mode="json"), "expected_version": 0}
        policy_for(queue, settings, SimpleNamespace(application_id=app_id, payload=payload))
        added, request = issue_request(
            repo, settings.orchestration_directory, app, "preparation", payload
        )
        if added:
            from .orchestration import safe_write

            safe_write(
                settings.orchestration_directory
                / "worker-bridge-wake"
                / f"preparation-{app_id}.json",
                {"application_id": app_id, "request_id": request.request_id},
            )
        return {
            "status": "queued" if added else "already_queued",
            "request_id": request.request_id,
            "message": "Queued in existing outbox; hosted completion is separate.",
        }


def dispatch(settings, command):
    action = command.get("action")
    app_id = command.get("applicationId")
    if type(app_id) is not int or app_id < 1:
        raise ValueError("Invalid application ID")
    current = next((a for a in run_cli("application-queue") if a["id"] == app_id), None)
    if not current:
        raise ValueError("Application not found")
    if protected(current.get("employer")):
        raise ValueError("Employer is excluded by candidate policy; no Site commands permitted")
    payload = json.loads(command.get("payload", "{}"))
    if action == "policy":
        return activate_policy(settings, payload, command["id"])
    if action == "prepare":
        # Staging uses SQLite transactions and deterministic request IDs. It does
        # not execute the worker or touch provider files, so it must coexist
        # with the long-lived orchestration runner.
        return prepare(settings, app_id)
    if action not in ACTIONS:
        raise ValueError("Unsupported command")
    args = [ACTIONS[action], str(app_id)]
    if action == "quality":
        detail = run_cli("application-show", str(app_id))
        version = detail["application"].get("materials_version")
        if version is None:
            return {
                "status": "awaiting_materials",
                "message": "No prepared CV yet. Quality checks become available after preparation.",
            }
        args += ["--materials-version", str(version)]
    if action == "review":
        args += ["--manual"]
    if action == "priority":
        value = payload.get("value")
        if type(value) is not int or not -100 <= value <= 100:
            raise ValueError("Invalid priority")
        args += [str(value), "--reason", "Candidate request from private AutoApply HQ"]
    if action == "approve":
        digest = payload.get("fingerprint", "")
        if not re.fullmatch("[a-f0-9]{64}", digest) or payload.get("manual") is not True:
            raise ValueError("Exact candidate-operated review is required")
        args += [
            "--candidate-authorised",
            "--fingerprint",
            digest,
            "--manual",
            "--reference",
            "AutoApply HQ explicit review click " + command["id"],
        ]
    return run_cli(*args)


def exchange(config, value):
    origin = config["site_url"]
    if origin != "https://autoapply.example.invalid":
        raise ValueError("Unexpected Site origin")
    request = Request(
        origin + "/api/agent",
        data=json.dumps(value).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + config["agent_secret"],
            "OAI-Sites-Authorization": "Bearer " + config["site_token"],
        },
        method="POST",
    )
    # Reject redirects rather than forwarding either credential elsewhere.
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    with urllib.request.build_opener(NoRedirect()).open(request, timeout=35) as response:
        if response.headers.get_content_type() != "application/json":
            raise ValueError("Site service authentication did not return JSON")
        return json.load(response)


def publish_result(config, journal, identifier, status, result):
    exchange(config, {"kind": "result", "id": identifier, "status": status, "result": result})
    with journal:
        journal.execute("INSERT OR IGNORE INTO command_receipts VALUES (?)", (identifier,))


def cycle(config, settings, journal):
    journal.execute("CREATE TABLE IF NOT EXISTS command_receipts (id TEXT PRIMARY KEY)")
    # Resend only durable results after an interrupted acknowledgement.
    # Never re-execute the underlying command.
    for identifier, status, saved in journal.execute(
        "SELECT c.id,c.status,c.result FROM commands c LEFT JOIN command_receipts r "
        "ON r.id=c.id WHERE r.id IS NULL ORDER BY c.rowid LIMIT 100"
    ).fetchall():
        publish_result(config, journal, identifier, status, json.loads(saved))
    response = exchange(config, {"kind": "exchange", "snapshot": snapshot(settings)})
    for command in response.get("commands", []):
        identifier = command["id"]
        previous = journal.execute(
            "SELECT status,result FROM commands WHERE id=?", (identifier,)
        ).fetchone()
        if previous:
            status, result = previous[0], json.loads(previous[1])
        else:
            # Durable intent before side effects. A crash here never replays a write.
            with journal:
                journal.execute(
                    "INSERT INTO commands VALUES (?,?,?)",
                    (
                        identifier,
                        "blocked",
                        json.dumps(
                            {"error": "Outcome uncertain after interruption; inspect backend"}
                        ),
                    ),
                )
            try:
                # Serialise only mutations with V2; V1 snapshot/network reads
                # remain independent of the responsive command consumer.
                from .hq_v2 import _command_lock

                with _command_lock:
                    result = dispatch(settings, command)
                status = "succeeded"
            except (
                ValueError,
                OSError,
                RuntimeError,
                QueueError,
                subprocess.TimeoutExpired,
            ) as exc:
                status, result = "blocked", {"error": str(exc)}
            with journal:
                journal.execute(
                    "UPDATE commands SET status=?,result=? WHERE id=?",
                    (status, json.dumps(result, default=str), identifier),
                )
        publish_result(config, journal, identifier, status, result)


def v2_publisher_tick(settings, journal=None):
    """Attempt one isolated V2 projection/command exchange without interrupting V1."""
    from .hq_v2 import publish_live_projection, record_heartbeat

    try:
        status = publish_live_projection(settings, journal)
    except Exception as exc:
        error = type(exc).__name__
        try:
            if isinstance(exc, HTTPError):
                headers = exc.headers or {}
                record_heartbeat(
                    "error",
                    error,
                    http_status=exc.code,
                    http_response={
                        "response_cf_challenge": headers.get("cf-mitigated", "").lower()
                        == "challenge",
                        "response_is_json": headers.get("Content-Type", "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                        == "application/json",
                        "response_is_cloudflare": headers.get("Server", "").lower()
                        == "cloudflare",
                    },
                )
            else:
                record_heartbeat("error", error)
        except Exception:
            pass
        return None, error
    try:
        record_heartbeat(status)
    except Exception as exc:
        return status, type(exc).__name__
    return status, None


def v2_publisher_enabled(path=V2_PUBLISH_CONFIG):
    """Fail closed unless the explicit local V2-only enable switch is valid."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    expected = {"enabled": True, "interval_seconds": V2_PUBLISH_INTERVAL_SECONDS}
    return value in (expected, {**expected, "submission_execution_enabled": True})


def v2_only_runtime(args, path=V2_PUBLISH_CONFIG):
    """Use V2 as the sole live sync path when its explicit switch is enabled."""
    return not args.once and v2_publisher_enabled(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--snapshot-check", action="store_true")
    parser.add_argument("--config", type=Path, default=Path("data/hq-agent.json"))
    args = parser.parse_args()
    settings = Settings()
    if args.snapshot_check:
        value = snapshot(settings)
        print(
            json.dumps(
                {
                    "applications": len(value["applications"]),
                    "protected": sum(a["protected"] for a in value["applications"]),
                    "policy": value["policy"],
                    "dry_run": value["dry_run"],
                }
            )
        )
        return
    v2_only = v2_only_runtime(args)
    config = None
    if not v2_only:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    with closing(sqlite3.connect("data/hq-agent-journal.sqlite3")) as journal:
        journal.execute(
            "CREATE TABLE IF NOT EXISTS commands "
            "(id TEXT PRIMARY KEY,status TEXT NOT NULL,result TEXT NOT NULL)"
        )
        with runner_lock(Path("data/hq-agent-lock")):
            from .hq_v2 import (
                V2_PUBLISH_CHECK_SECONDS,
                V2_PUBLISH_RETRY_SECONDS,
                command_pickup_loop,
                projection_due,
                projection_signature,
                resume_after_projection,
            )

            stop = threading.Event()
            stop_request = Path("data/hq-agent-lock/stop.request")
            pickup = None
            if v2_only:
                pickup = threading.Thread(
                    target=command_pickup_loop,
                    args=(settings, stop),
                    name="hq-v2-command-pickup",
                    daemon=True,
                )
                pickup.start()
            try:
                last_signature = None
                last_published_at = None
                next_projection_attempt = 0.0
                while True:
                    if v2_only:
                        now = time.monotonic()
                        signature = projection_signature(settings)
                        if now >= next_projection_attempt and projection_due(
                            last_signature, signature, last_published_at, now
                        ):
                            status, error = v2_publisher_tick(settings)
                            if not error and status in {"accepted", "unchanged"}:
                                last_signature = signature
                                last_published_at = now
                                next_projection_attempt = 0.0
                                print("HQ V2 projection " + status, flush=True)
                                resume_after_projection(settings)
                            else:
                                reason = error or str(status)
                                print(
                                    "HQ V2 projection needs attention: " + reason,
                                    flush=True,
                                )
                                next_projection_attempt = (
                                    time.monotonic() + V2_PUBLISH_RETRY_SECONDS
                                )
                    else:
                        try:
                            cycle(config, settings, journal)
                            print("HQ legacy exchange verified", flush=True)
                        except Exception as exc:
                            # Deliberately omit provider bodies, credentials and candidate data.
                            print(
                                "HQ legacy connection needs attention: " + type(exc).__name__,
                                flush=True,
                            )
                            if args.once:
                                raise SystemExit(1) from None
                    if args.once:
                        return
                    if stop_request.exists():
                        stop_request.unlink()
                        return
                    delay = (
                        V2_PUBLISH_CHECK_SECONDS
                        if v2_only
                        else max(15, int(config.get("poll_seconds", 20)))
                    )
                    stop.wait(delay)
            finally:
                stop.set()
                if pickup:
                    pickup.join()


if __name__ == "__main__":
    main()
