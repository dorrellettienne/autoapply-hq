"""Scoped V2 Site command adapters over existing Python application handlers."""

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from hiringcafe_autoapply.services.application_submission import ScreeningAnswer

from .hq import dispatch, run_cli
from .hq_read import projection
from .hq_scope import employer_allowed


def _source_vacancy(data, source_id):
    return next(
        (
            row
            for row in data["vacancies"]
            if row["source_id"] == source_id and employer_allowed(row.get("employer"))
        ),
        None,
    )


def _application(data, app_id):
    app = next((row for row in data["applications"] if row["id"] == app_id), None)
    if not app:
        return None
    vacancy = next((row for row in data["vacancies"] if row["id"] == app["vacancy_id"]), None)
    return app if vacancy and employer_allowed(vacancy.get("employer")) else None


def _receipt(action, result):
    """Keep only non-sensitive receipt metadata in the Site command table."""
    if action == "local_action":
        return {"summary": result.get("summary", "Backend operation completed.")}
    if action == "review":
        fingerprint = result.get("fingerprint")
        materials_version = result.get("materials_version")
        if not result.get("blockers") and isinstance(fingerprint, str) and len(fingerprint) == 64:
            receipt = {"summary": "Current review snapshot is ready.", "fingerprint": fingerprint}
            if isinstance(materials_version, int):
                receipt["materials_version"] = materials_version
            return receipt
        return {"summary": "Review is blocked; refresh and resolve the listed requirements."}
    if action == "revoke":
        return {
            "summary": "Approval revocation recorded.",
            "invalidated": bool(result.get("invalidated")),
        }
    if action == "prepare":
        receipt = {"summary": "Eligible CV preparation request entered the existing Python outbox."}
        if isinstance(result.get("request_id"), str):
            receipt["request_id"] = result["request_id"]
        return receipt
    if action == "approve":
        receipt = {"summary": "Exact reviewed materials version approved."}
        if isinstance(result.get("fingerprint"), str):
            receipt["fingerprint"] = result["fingerprint"]
        if isinstance(result.get("materials_version"), int):
            receipt["materials_version"] = result["materials_version"]
        return receipt
    return {
        "summary": {
            "interested": "Interest recorded in the application queue.",
            "decline": "Decline recorded in application history.",
            "priority": "Priority saved.",
            "history": "Application history confirmation saved.",
            "screening": "Candidate-confirmed screening answer saved.",
            "preferences": "Candidate preferences saved.",
            "quality": "Current CV quality status checked.",
        }.get(action, "Backend operation completed.")
    }


def _with_json_input(value, *args):
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".json", delete=False
        ) as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            path = Path(stream.name)
        return run_cli("--input", str(path), *args)
    finally:
        if path:
            path.unlink(missing_ok=True)


def _preferences(payload):
    exported = run_cli("candidate-export")
    rows = exported.get("records", []) if isinstance(exported, dict) else []
    existing = next((row for row in rows if row.get("id") == "preferences"), {})
    now = datetime.now(UTC).isoformat()
    record = {
        "id": "preferences",
        "kind": "preferences",
        "source": {
            "kind": "candidate",
            "locator": "Owner-confirmed AutoApply HQ preference update",
        },
        "verification": "self_reported",
        "updated_at": now,
        "references": [],
        "locations": payload.get("locations", existing.get("locations") or []),
        "arrangements": payload.get("arrangements", existing.get("arrangements") or []),
        "desired_roles": existing.get("desired_roles"),
        "minimum_annual_gbp": payload.get("salary_floor_gbp", existing.get("minimum_annual_gbp")),
        "constraints": existing.get("constraints"),
    }
    imported = _with_json_input({"version": 1, "records": [record]}, "candidate-import")
    conflict = next(
        (row for row in imported.get("conflicts", []) if row.get("id") == "preferences"), None
    )
    revision = conflict.get("incoming_revision") if conflict else None
    if isinstance(revision, str):
        run_cli("candidate-approve", "preferences", "--revision", revision)
    else:
        run_cli("candidate-approve", "preferences")
    return {"updated": True}


def dispatch_v2(settings, command, *, current=None):
    """Recheck V2 scope/freshness, then delegate only bounded existing backend handlers."""
    action = command.get("action")
    payload = command.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Invalid command payload")
    current = current if current is not None else projection(settings)
    expected = command.get("expected_generated_at")
    try:
        expected_at = datetime.fromisoformat(expected.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Command has no valid source freshness fence") from None
    age = (
        datetime.fromisoformat(current["generated_at"].replace("Z", "+00:00")) - expected_at
    ).total_seconds()
    if age < -30 or age > 120:
        raise ValueError("Command source is stale; refresh the workspace")
    app_id = command.get("application_id")
    if type(app_id) is not int or app_id < 0:
        raise ValueError("Invalid application ID")
    if app_id and action != "local_action" and _application(current, app_id):
        from .local_hq import require_worker_action
        from .worker_claim import open_queue

        with open_queue(settings) as queue:
            require_worker_action(queue, app_id, action)
    source_id = payload.get("source_id")
    if action in {"interested", "decline"}:
        if not isinstance(source_id, str) or not _source_vacancy(current, source_id):
            raise ValueError("Vacancy is unavailable or excluded by candidate policy")
        app = _application(current, app_id) if app_id else None
        if app_id and not app:
            raise ValueError("Application is unavailable or excluded by candidate policy")
        if app:
            vacancy = next(
                (row for row in current["vacancies"] if row["id"] == app["vacancy_id"]), None
            )
            if not vacancy or vacancy["source_id"] != source_id:
                raise ValueError("Application does not match the selected vacancy")
        if action == "interested":
            added = run_cli("application-add", source_id) if not app_id else None
            selected_id = app_id or (added[0]["id"] if added else None)
            if type(selected_id) is not int:
                raise ValueError("Application could not be recorded")
            from .bridge import authorise_interest
            from .local_hq import policy_context, require_worker_action, safe_write, writable_queue

            with writable_queue(settings) as queue:
                require_worker_action(queue, selected_id, "interested")
                _, _, policy_token = policy_context(queue, settings)
                if not policy_token:
                    raise ValueError("Existing private preparation permission must be renewed")
                authorise_interest(
                    queue,
                    settings,
                    selected_id,
                    "Candidate Interested click from private AutoApply HQ "
                    + str(command.get("id")),
                    expected_policy=policy_token,
                )
            safe_write(
                settings.orchestration_directory
                / "worker-bridge-wake"
                / f"candidate-interest-{selected_id}.json",
                {
                    "kind": "candidate_interest",
                    "application_id": selected_id,
                    "at": datetime.now(UTC).isoformat(),
                },
            )
            return {"status": "preparation_authorised", "application_id": selected_id}
        expected_state = payload.get("expected_state")
        if app and app.get("stage") != expected_state:
            raise ValueError("Application changed since this view; refresh before declining")
        if app_id == 0:
            added = run_cli("application-add", source_id)
            app_id = added[0]["id"] if added else None
            if not isinstance(app_id, int):
                raise ValueError("Could not establish a local application record")
        detail = run_cli("application-show", str(app_id))
        stored = detail.get("application", {})
        state = stored.get("state")
        if state == "withdrawn":
            return {"status": "already_declined"}
        if not isinstance(state, str):
            raise ValueError("Current application state is unavailable")
        return run_cli("application-transition", str(app_id), "withdrawn", "--from-state", state)
    if action == "preferences":
        return _preferences(payload)
    if app_id < 1 or not _application(current, app_id):
        raise ValueError("Application is unavailable or excluded by candidate policy")
    if action == "local_action":
        from .local_hq import action as local_action

        permitted = {
            "correct_not_applied",
            "employer_link",
            "recheck_employer",
            "not_applied",
            "already_applied",
            "interest",
            "prepare",
            "location",
            "answer",
            "approve",
            "revoke",
            "execute",
            "confirm_receipt",
        }
        values = payload.get("values")
        if not isinstance(values, dict) or values.get("action") not in permitted:
            raise ValueError("Unsupported local operation")
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError("Local operation values must be strings")
        if "id" in values:
            raise ValueError("Application identity must come from the command")
        execution_settings = settings
        if values["action"] == "execute":
            config = json.loads(Path("data/hq-agent-v2.json").read_text(encoding="utf-8"))
            if config.get("submission_execution_enabled") is not True:
                raise ValueError("Hosted submission execution is disabled")
            execution_settings = settings.model_copy(
                update={"environment": "production", "dry_run": False}
            )
        message = local_action(execution_settings, {**values, "id": str(app_id)})
        return {"summary": message}
    normalized = {
        "id": command.get("id"),
        "action": action,
        "applicationId": app_id,
        "payload": json.dumps(payload, separators=(",", ":")),
    }
    if action == "history":
        status, reference = payload.get("status"), payload.get("reference")
        if status not in {
            "clear",
            "previously_submitted",
            "submission_unverified",
        } or not isinstance(reference, str):
            raise ValueError("History confirmation requires a status and evidence reference")
        return run_cli("application-reconcile", str(app_id), status, "--reference", reference)
    if action == "screening":
        answer = ScreeningAnswer.model_validate(payload)
        return _with_json_input(
            answer.model_dump(mode="json"),
            "application-screening-save",
            str(app_id),
            "--candidate-authorised",
        )
    if action == "revoke":
        return run_cli("application-submission-invalidate", str(app_id))
    if action == "approve":
        detail = run_cli("application-show", str(app_id)).get("application", {})
        if detail.get("materials_version") != payload.get("materials_version"):
            raise ValueError("Materials changed after review; refresh before approving")
        normalized["payload"] = json.dumps(payload, separators=(",", ":"))
        result = dispatch(settings, normalized)
        if isinstance(result, dict):
            result["materials_version"] = payload["materials_version"]
        return result
    if action in {"priority", "prepare", "review", "quality", "history"}:
        if action == "priority":
            value = payload.get("value")
            if type(value) is not int or not -100 <= value <= 100:
                raise ValueError("Invalid priority")
            return dispatch(settings, normalized)
        if action == "review":
            result = run_cli("application-submission-review", str(app_id), "--manual")
            detail = run_cli("application-show", str(app_id)).get("application", {})
            result["materials_version"] = detail.get("materials_version")
            return result
        if action == "quality":
            detail = run_cli("application-show", str(app_id)).get("application", {})
            version = detail.get("materials_version")
            if not isinstance(version, int):
                return {"status": "awaiting_materials"}
            return run_cli(
                "application-quality-show", str(app_id), "--materials-version", str(version)
            )
        return dispatch(settings, normalized)
    raise ValueError("Unsupported V2 command")
