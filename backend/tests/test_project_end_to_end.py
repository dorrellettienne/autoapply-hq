"""One identity/database set from discovery to confirmed tracker receipt.

Only external discovery/Docs/AI replies and employer/Sheets I/O are simulated.
Queue transitions, V2 commands, receipts, exports, quality, approvals and tracker
generation use the production code. All paths live beneath pytest tmp_path.
"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from uuid import uuid4

import pytest
from test_orchestration import run_synthetic_preparation_chain

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services import hq, hq_read, hq_v2, local_hq, tracker_sync
from hiringcafe_autoapply.services.application_browser import latest_observation, save_observation
from hiringcafe_autoapply.services.application_history import export_tracker_update
from hiringcafe_autoapply.services.application_submission import attempts
from hiringcafe_autoapply.services.bridge import PreparationPolicy, set_policy
from hiringcafe_autoapply.services.ops_dashboard import projection as dashboard_projection
from hiringcafe_autoapply.services.ops_dashboard import tracker_rows
from hiringcafe_autoapply.services.orchestration import read_json, safe_write


class OfflineEmployer:
    """External employer boundary; exercise production form filling offline."""

    def submit(self, snapshot, before_action):
        from playwright.sync_api import sync_playwright

        from hiringcafe_autoapply.services.application_submission import Confirmation
        from hiringcafe_autoapply.services.greenhouse_submission import fill_approved_form

        rows = snapshot["fields"]
        controls = []
        for index, row in enumerate(rows):
            controls.append(
                f'<label for="f{index}">{escape(row["label"])}</label>'
                f'<input id="f{index}" type="{escape(row["type"])}" required>'
            )
        with sync_playwright() as p:
            with p.chromium.launch(channel="msedge", headless=True) as browser:
                page = browser.new_page(offline=True, service_workers="block")
                page.route("**/*", lambda route: route.abort())
                page.set_content(
                    "<form>"
                    + "".join(controls)
                    + '<button>Submit application</button></form><p role="status"></p>'
                    + """<script>document.querySelector('form').onsubmit = e => {
                    e.preventDefault(); document.querySelector('[role=status]').textContent =
                    'Application received. SYN-PROJECT-001'; };</script>"""
                )
                fill_approved_form(page.locator("form"), rows, cv_upload=snapshot["cv_upload"])
                cv = next(row for row in rows if row["type"] == "file")
                assert Path(cv["value"]).read_bytes().startswith(b"%PDF-")
                assert (
                    page.locator("input[type=file]").evaluate("element => element.files[0].name")
                    == snapshot["cv_upload"]["filename"]
                )
                before_action()
                page.get_by_role("button", name="Submit application").click()
                assert (
                    page.get_by_role("status").inner_text()
                    == "Application received. SYN-PROJECT-001"
                )
        return Confirmation(
            kind="synthetic_confirmation",
            reference="SYN-PROJECT-001",
            observed_at=datetime.now(UTC),
        )


@pytest.mark.parametrize(
    "manual", [False, True, "external"], ids=["automatic", "manual-confirmed", "external-manual"]
)
def test_one_application_from_discovery_through_site_commands_to_tracker(
    tmp_path, monkeypatch, manual
):
    trace = []
    delivered = []
    journal_path = tmp_path / "command-journal.sqlite3"
    monkeypatch.setattr(hq, "ROOT", tmp_path)
    interrupted = set()

    def post_result(*args):
        if args[0] not in interrupted:
            interrupted.add(args[0])
            raise OSError("Simulated lost website acknowledgement")
        delivered.append(args)

    monkeypatch.setattr(hq_v2, "_post_result", post_result)
    # This boundary normally uploads PDF bytes and returns the same projection.
    monkeypatch.setattr(
        hq_v2,
        "prepare_projection",
        lambda s, sample_ids=None: hq_read.projection(s, sample_ids=sample_ids),
    )
    monkeypatch.setattr(local_hq, "GreenhouseSubmission", lambda *_: OfflineEmployer())

    def state(settings):
        data = hq_read.projection(settings)
        assert len(data["applications"]) == 1
        assert data["applications"][0]["id"] == 1
        return data, data["applications"][0]

    def send(settings, action, payload, expected_status="completed"):
        data, _ = state(settings)
        command = {
            "id": str(uuid4()),
            "action": action,
            "application_id": 1,
            "payload": payload,
            "expected_generated_at": data["generated_at"],
        }
        # Kill the transport acknowledgement after the durable backend write.
        with sqlite3.connect(journal_path) as journal:
            with pytest.raises(OSError, match="lost website acknowledgement"):
                hq_v2._process_site_commands(settings, journal, [command], data, "test", "test")
        # A fresh journal connection represents the next publisher process.
        with sqlite3.connect(journal_path) as journal:
            hq_v2._process_site_commands(settings, journal, [command], data, "test", "test")
            row = journal.execute(
                "SELECT status,result FROM hq_v2_commands WHERE id=?", (command["id"],)
            ).fetchone()
            assert row[0] == expected_status, row
            # Lost acknowledgement/restart must not execute the command twice.
            hq_v2._process_site_commands(settings, journal, [command], data, "test", "test")
            assert (
                journal.execute(
                    "SELECT count(*) FROM hq_v2_commands WHERE id=?", (command["id"],)
                ).fetchone()[0]
                == 1
            )
        trace.append({"command": action, "status": row[0], "lost_ack_recovered": True})
        return json.loads(row[1])

    def local(settings, verb, **values):
        _, app = state(settings)
        return send(
            settings,
            "local_action",
            {"values": {"action": verb, "token": app["local_controls"]["token"], **values}},
        )

    def hook(phase, settings):
        if phase == "discovered":
            settings.bridge_folder_id = "folder"
            for name in (
                "database_path",
                "application_database_path",
                "candidate_database_path",
                "orchestration_directory",
                "google_cv_document_id",
                "bridge_folder_id",
            ):
                monkeypatch.setenv("HIRINGCAFE_" + name.upper(), str(getattr(settings, name)))
            with local_hq.writable_queue(settings) as queue:
                set_policy(
                    queue.repo,
                    PreparationPolicy(
                        expires_at=datetime.now(UTC) + timedelta(hours=2),
                        application_ids=[1],
                        evidence_ids=["profile"],
                        master_document_id="test-master",
                        private_folder_id="folder",
                        approval_reference="Synthetic whole-project acceptance only",
                    ),
                )
            data, app = state(settings)
            source = data["vacancies"][0]["source_id"]
            send(settings, "interested", {"source_id": source})
            with local_hq.writable_queue(settings) as queue:
                assert queue.repo.get(1).manual_priority == 100
                assert (
                    sum(
                        e["action"] == "private_preparation_interest" for e in queue.repo.history(1)
                    )
                    == 1
                )
        elif phase == "history":
            _, pending = state(settings)
            assert "Confirm whether you previously applied" in pending["questions"]
            assert not pending["review_ready"]
            assert "confirm application history" in pending["progress"]["label"]
            send(
                settings,
                "history",
                {"status": "clear", "reference": "Synthetic candidate: never applied"},
            )
        elif phase == "answers":
            with local_hq.writable_queue(settings) as queue:
                old = latest_observation(queue.repo, 1)
                raw = {
                    k: v
                    for k, v in old.items()
                    if k not in {"fingerprint", "first_observed_at", "observed_at"}
                }
                raw["fields"] += [
                    {
                        "id": "browser-22222222222222222222",
                        "type": "text",
                        "label": "Availability",
                        "requirement": "required",
                        "category": "question",
                        "candidate_input": True,
                    },
                    {
                        "id": "browser-33333333333333333333",
                        "type": "file",
                        "label": "Resume",
                        "requirement": "required",
                        "category": "cv",
                        "candidate_input": False,
                    },
                ]
                save_observation(queue.repo, 1, raw)
            _, pending = state(settings)
            assert "Availability" in pending["questions"]
            assert pending["stage"] == "needs_candidate_input"
            assert pending["approval"] == "none" and not pending["review_ready"]
            local(
                settings,
                "answer",
                field="browser-22222222222222222222",
                value="Four weeks",
                remember="no",
            )
            assert "Availability" not in state(settings)[1]["questions"]

    settings = run_synthetic_preparation_chain(monkeypatch, tmp_path, False, flow_hook=hook)
    data, app = state(settings)
    assert app["review_ready"], app["blockers"]
    assert app["workflow_group"] == "review"
    assert app["progress"]["ready"]
    assert app["cv"]["version"] == 1
    assert app["approval"] == "none" and app["submission"] == "none"
    trace.append({"stage": "registered_cv_ready_for_review", "application_id": 1})
    baseline = tracker_rows(dashboard_projection(settings))
    remote = {"rows": baseline["rows"]}
    monkeypatch.setattr(tracker_sync, "remote_rows", lambda _: remote["rows"])
    safe_write(settings.orchestration_directory / "dashboard/tracker.json", baseline)
    assert tracker_sync.sync(settings, "bootstrap")["status"] == "baseline_verified"

    if manual == "external":
        send(settings, "history", {
            "status": "submission_unverified",
            "reference": "Synthetic candidate attempted manual submission without confirmation",
        })
        _, uncertain = state(settings)
        assert uncertain["submission"] == "uncertain"
        assert uncertain["stage"] == "submission_uncertain"
        assert not uncertain["review_ready"]
        with local_hq.writable_queue(settings) as queue:
            assert export_tracker_update(queue, queue.repo.get(1)).status == "submission_unverified"
        uncertain_dashboard = dashboard_projection(settings)["applications"][0]
        assert uncertain_dashboard["status"] == "Submission recorded; confirmation needed"
        send(settings, "history", {
            "status": "previously_submitted",
            "reference": "Synthetic candidate confirms employer receipt SYN-EXTERNAL-001",
        })
        _, confirmed = state(settings)
        assert confirmed["workflow_group"] == "applied"
        assert confirmed["submission"] == "confirmed"
        assert confirmed["approval"] == "none"
        confirmed_dashboard = dashboard_projection(settings)["applications"][0]
        assert confirmed_dashboard["status"] == "Application recorded as submitted"
        assert confirmed_dashboard["group"] == "history"
        assert not confirmed_dashboard["approval_ready"]
        with local_hq.writable_queue(settings) as queue:
            assert attempts(queue.repo, 1) == []
            update = export_tracker_update(queue, queue.repo.get(1))
            assert update.status == "submitted"
            assert update.confirmation_reference
        assert all(item[1] == "completed" for item in delivered)
        return

    if manual:
        with local_hq.writable_queue(settings) as queue:
            old = latest_observation(queue.repo, 1)
            raw = {
                k: v
                for k, v in old.items()
                if k not in {"fingerprint", "first_observed_at", "observed_at"}
            }
            raw["platform"] = "bamboohr"
            save_observation(queue.repo, 1, raw)

    def approve():
        _, app = state(settings)
        assert app["review_ready"], app["blockers"]
        local(
            settings,
            "approve",
            review=app["review_snapshot"]["fingerprint"],
            manual="yes" if manual else "no",
        )
        assert state(settings)[1]["approval"] == "current"

    approve()
    local(
        settings, "answer", field="browser-22222222222222222222", value="Six weeks", remember="no"
    )
    _, corrected = state(settings)
    assert corrected["approval"] != "current"
    assert corrected["cv"]["version"] == 1
    approve()
    _, approved = state(settings)
    expected = approved["review_snapshot"]["fingerprint"]
    with local_hq.writable_queue(settings) as queue:
        checked, _ = local_hq.current_review(queue, 1)
        pdf = next(
            f["value"]
            for f in checked["snapshot"]["fields"]
            if f["id"] == "browser-33333333333333333333"
        )
        assert Path(pdf).read_bytes().startswith(b"%PDF-")
        pdf_hash = fingerprint(Path(pdf).read_bytes().hex())
    Path("data").mkdir(exist_ok=True)
    safe_write(Path("data/hq-agent-v2.json"), {"submission_execution_enabled": True})
    local(settings, "execute", review=expected, manual="yes" if manual else "no")
    if manual:
        _, pending = state(settings)
        assert pending["submission"] == "uncertain"
        with local_hq.writable_queue(settings) as queue:
            [attempt] = attempts(queue.repo, 1)
        local(
            settings,
            "confirm_receipt",
            attempt=attempt["attempt_id"],
            confirmation="candidate_submission",
            confirmed="yes",
        )
    _, submitted = state(settings)
    assert submitted["stage"] == "confirmed_submission"
    assert submitted["submission"] == "confirmed"
    with local_hq.writable_queue(settings) as queue:
        update = export_tracker_update(queue, queue.repo.get(1))
        assert update.status == "submitted"
        assert update.confirmation_reference
        assert len(attempts(queue.repo, 1)) == 1

    plan = tracker_rows(dashboard_projection(settings))
    assert len(plan["rows"]) == 2
    assert plan["rows"][1][0] == 1
    assert tracker_sync.sync(settings, "prepare")["status"] == "prepared_not_written"
    pending_path = settings.orchestration_directory / "dashboard/tracker-pending.json"
    pending = read_json(pending_path)
    assert pending["rows"][1][0] == 1
    from hiringcafe_autoapply.storage.application_repository import QueueError

    with pytest.raises(QueueError, match="not yet verified"):
        tracker_sync.sync(settings, "verify")
    # Simulate only the external Sheets write, then use the real readback validator.
    remote["rows"] = pending["rows"]
    assert tracker_sync.sync(settings, "verify")["status"] == "tracker_sync_verified"
    assert not pending_path.exists()
    assert tracker_sync.sync(settings, "prepare")["status"] == "unchanged"
    assert state(settings)[1]["stage"] == "confirmed_submission"
    from hiringcafe_autoapply.services.application_history import (
        Evidence,
        import_evidence,
        reconcile_history,
    )

    # Simulate an exact employer outcome arriving later, for this same application.
    with local_hq.writable_queue(settings) as queue:
        job, _ = queue.vacancies.resolve(queue.repo.get(1).hiringcafe_id)
        message = Evidence(
            locator="aabbccdd00112233",
            employer=job.employer,
            role=job.title,
            hiringcafe_id=job.hiringcafe_id,
            status="interview",
            message_at=datetime.now(UTC),
        )
        import_evidence(queue.repo, "gmail", [message], immutable=True)
        reconcile_history(queue, 1, persist=True)
        outcome = export_tracker_update(queue, queue.repo.get(1), employer_response=True)
        assert outcome.status == "employer_response_received"
    assert "interview" in state(settings)[1]["history"]["outcomes"]
    assert tracker_sync.sync(settings, "prepare")["status"] == "prepared_not_written"
    pending = read_json(pending_path)
    remote["rows"] = pending["rows"]
    assert tracker_sync.sync(settings, "verify")["status"] == "tracker_sync_verified"
    plan = tracker_rows(dashboard_projection(settings))
    trace.append({"stage": "interview_outcome_tracked", "application_id": 1})
    assert all(item[1] == "completed" for item in delivered)
    safe_write(
        tmp_path / "whole-project-receipt.json",
        {
            "application_id": 1,
            "route": "manual" if manual else "automatic",
            "final_stage": submitted["stage"],
            "pdf_fingerprint": pdf_hash,
            "tracker_fingerprint": plan["fingerprint"],
            "trace": trace,
            "external_boundaries": "synthetic discovery/Docs/AI/Sheets and offline employer",
            "production_data_touched": False,
        },
    )
