from datetime import UTC, datetime, timedelta
from threading import Thread

import pytest
from playwright.sync_api import Error, sync_playwright
from test_application_queue import workspace  # noqa: F401
from test_local_hq import add, local, observation  # noqa: F401

from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.services import local_hq as ui
from hiringcafe_autoapply.services.application_submission import answers, attempts
from hiringcafe_autoapply.services.bridge import PreparationPolicy, set_policy


@pytest.fixture
def browser_ui(local):  # noqa: F811
    q, repo, settings = local
    with ui.LocalServer(settings) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch(channel="msedge", headless=True)
                except Error as exc:
                    pytest.skip(f"Local Edge unavailable: {type(exc).__name__}")
                with browser:
                    context = browser.new_context()
                    page = context.new_page()
                    page.route(
                        "**/*",
                        lambda r: (
                            r.continue_()
                            if r.request.url.startswith(server.origin + "/")
                            else r.abort()
                        ),
                    )
                    page.on("dialog", lambda dialog: dialog.accept())
                    assert page.goto(server.origin + "/?key=" + server.bootstrap).status == 200
                    yield q, repo, settings, server, page
        finally:
            server.shutdown()
            thread.join(timeout=10)


def click(page, label, container=None):
    scope = container or page
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/action")
    ) as response:
        scope.get_by_role("button", name=label, exact=True).click()
    actual = response.value
    assert actual.status == 303
    assert actual.request.header_value("origin") == actual.url.rsplit("/", 1)[0]
    page.wait_for_load_state()
    assert not page.locator(".note.error").count(), page.locator(".note.error").all_text_contents()


def test_actual_browser_interested_history_decline_and_preparation(browser_ui):
    q, repo, settings, server, page = browser_ui
    fresh = datetime.now(UTC) - timedelta(hours=1)
    interested = add(q, repo, "interest", posted_at=fresh)
    previous = add(q, repo, "previous", posted_at=fresh)
    prep = add(q, repo, "preparation", posted_at=fresh)
    set_policy(
        q.repo,
        PreparationPolicy(
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            application_ids=[prep.id],
            evidence_ids=["employment"],
            master_document_id="synthetic-master",
            private_folder_id="synthetic-folder",
            approval_reference="Synthetic browser acceptance only",
        ),
    )
    observation(q, prep)
    page.goto(server.origin + "/?tab=opportunities")
    card = page.locator("article.job").filter(
        has=page.locator("small", has_text=f"#{interested.id}")
    )
    click(page, "Confirm & prepare CV", card)
    assert q.repo.get(interested.id).manual_priority == 100
    assert "Interest saved" in page.locator("[role=status]").inner_text()
    page.goto(server.origin + f"/application/{interested.id}")
    click(page, "No, never applied")
    assert q.repo.get(interested.id).history_status == "clear"
    click(page, "Decline vacancy")
    assert q.repo.get(interested.id).state == State.WITHDRAWN
    page.goto(server.origin + f"/application/{previous.id}")
    click(page, "Yes, already applied")
    assert q.repo.get(previous.id).history_status == "previously_submitted"
    page.goto(server.origin + f"/application/{prep.id}")
    click(page, "No, never applied")
    click(page, "Confirm & prepare CV")
    from hiringcafe_autoapply.services.private_preparation import stage_batch

    with ui.writable_queue(settings) as work:
        assert stage_batch(work, settings, settings.orchestration_directory)["created"] == 1
    assert q.repo.db.execute("SELECT count(*) FROM orchestration_requests").fetchone()[0] == 1
    assert not q.repo.get(prep.id).approved_version
    assert not attempts(q.repo, prep.id)


def test_actual_browser_answers_approve_revoke_and_receipt(browser_ui, monkeypatch):
    q, repo, settings, server, page = browser_ui
    app = add(q, repo, "review")
    q.reconcile(app.id, "clear", "Synthetic evidence")
    observation(q, app)
    # The existing native-materials test suite verifies file registration;
    # use a synthetic registered response here to isolate real UI transport.
    q.repo.save(
        q.repo.get(app.id).model_copy(
            update={"materials_version": 1, "materials_fingerprint": "a" * 64}
        )
    )
    q.repo.db.commit()
    from types import SimpleNamespace

    monkeypatch.setattr(
        ui, "quality_status", lambda *_: {"outcome": "passed", "fingerprint": "b" * 64}
    )
    monkeypatch.setattr(
        ui, "load_materials", lambda *_: (None, SimpleNamespace(cv_content="Synthetic CV"))
    )
    field = "browser-" + "1" * 20

    def exact_review(queue, app_id, *, manual=False):
        saved = answers(queue.repo, app_id)
        row = {
            "id": field,
            "label": "Notice Period",
            "type": "text",
            "category": "personal_confirmation",
            "requirement": "required",
            "value": saved.get(field, {}).get("value"),
        }
        snapshot = {
            "application_id": app_id,
            "fields": [
                row,
                {
                    "id": "browser-" + "2" * 20,
                    "label": "Optional comments",
                    "type": "text",
                    "category": "other",
                    "requirement": "optional",
                    "value": None,
                },
            ],
            "materials_version": 1,
            "submission_mode": "manual",
        }
        blockers = (
            []
            if row["value"] and saved.get("location_fit")
            else ["candidate_location_and_working_constraints_unconfirmed"]
        )
        return {
            "blockers": blockers,
            "snapshot": snapshot,
            "fingerprint": fingerprint(snapshot),
            "approval_current": queue.repo.get(app_id).state == State.APPROVED,
        }

    monkeypatch.setattr(
        ui, "current_review", lambda queue, app_id: (exact_review(queue, app_id, manual=True), True)
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.application_submission.review", exact_review)
    page.goto(server.origin + f"/application/{app.id}")
    page.get_by_role("textbox", name="Notice Period", exact=True).fill("4 weeks")
    page.get_by_label("Remember for future matching applications").check()
    click(
        page,
        "Save answer",
        page.locator(".field").filter(
            has=page.get_by_role("textbox", name="Notice Period", exact=True)
        ),
    )
    assert answers(q.repo, app.id)["notice_period"]["value"] == "4 weeks"
    assert q.repo.get(app.id).state != State.REVIEW
    click(page, "Confirm this role's working requirements")
    assert q.repo.get(app.id).state == State.REVIEW
    assert not q.repo.get(app.id).approved_version
    assert not attempts(q.repo, app.id)
    assert "1 of 1 required fields complete" in page.locator("body").inner_text()
    assert "Ready for final approval" in page.locator("body").inner_text()
    click(page, "Approve application")
    assert q.repo.get(app.id).state == State.APPROVED
    assert not attempts(q.repo, app.id)
    assert not page.get_by_role("button", name="Start manual application").count()
    click(page, "Revoke approval")
    assert q.repo.get(app.id).state == State.REVIEW
    click(page, "Approve application")
    # Only isolated fixtures allow a production-mode manual reservation.
    server.settings = settings.model_copy(update={"dry_run": False, "environment": "production"})
    page.reload()
    click(page, "Start manual application")
    assert q.repo.get(app.id).state == State.SUBMITTING
    assert len(attempts(q.repo, app.id)) == 1
    click(page, "Mark applied")
    assert q.repo.get(app.id).state == State.SUBMITTED


def test_actual_browser_confirmation_cancel_is_not_a_write(browser_ui):
    q, repo, _, server, page = browser_ui
    app = add(q, repo, "cancel")
    page.goto(server.origin + f"/application/{app.id}")
    # A separate page has no accept-all dialog listener.
    second = page.context.new_page()
    second.on("dialog", lambda dialog: dialog.dismiss())
    second.goto(server.origin + f"/application/{app.id}")
    second.get_by_role("button", name="Decline vacancy").click()
    assert q.repo.get(app.id).state == State.QUEUED
    second.close()


def test_verified_questions_available_before_cv(browser_ui):
    from hiringcafe_autoapply.services.application_browser import (
        latest_observation,
        save_observation,
    )

    q, repo, settings, server, page = browser_ui
    app = add(q, repo, "early-input", posted_at=datetime.now(UTC) - timedelta(hours=1))
    set_policy(
        q.repo,
        PreparationPolicy(
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            application_ids=[app.id],
            evidence_ids=["employment"],
            master_document_id="synthetic-master",
            private_folder_id="synthetic-folder",
            approval_reference="Synthetic existing policy",
        ),
    )
    page.goto(server.origin + f"/application/{app.id}")
    click(page, "Confirm & prepare CV")
    click(page, "No, never applied")
    assert "Employer application URL" in page.locator("body").inner_text()
    assert page.get_by_role("button", name="Save answer", exact=True).count() == 0
    observation(q, app)
    obs = latest_observation(q.repo, app.id)
    field = "browser-" + "7" * 20
    obs = {
        k: v for k, v in obs.items() if k not in {"fingerprint", "observed_at", "first_observed_at"}
    }
    obs["fields"] = [
        {
            "id": field,
            "label": "Notice Period",
            "type": "text",
            "category": "personal_confirmation",
            "requirement": "required",
        },
        {
            "id": "browser-" + "8" * 20,
            "label": "First name",
            "type": "text",
            "category": "first_name",
            "requirement": "required",
        },
        {
            "id": "browser-" + "9" * 20,
            "label": "CV",
            "type": "file",
            "category": "cv",
            "requirement": "required",
        },
    ]
    save_observation(q.repo, app.id, obs)
    page.goto(server.origin + "/")
    assert "Need your input" in page.locator("body").inner_text()
    assert "Your input: 1 required answers" in page.locator("body").inner_text()
    page.goto(server.origin + f"/application/{app.id}")
    assert page.get_by_role("textbox", name="First name", exact=True).count() == 0
    page.get_by_role("textbox", name="Notice Period", exact=True).fill("4 weeks")
    page.get_by_label("Remember for future matching applications").check()
    click(page, "Save answer")
    assert answers(q.repo, app.id)[field]["value"] == "4 weeks"
    assert answers(q.repo, app.id)["notice_period"]["scope"] == "recurring"
    assert not q.repo.get(app.id).materials_version
    assert not q.repo.get(app.id).approved_version
    assert page.get_by_role("button", name="Approve application", exact=True).count() == 0
    assert not attempts(q.repo, app.id)


def test_live_cv_progress_polls_without_reloading_form(browser_ui, monkeypatch):
    q, repo, settings, server, page = browser_ui
    app = add(q, repo, "progress-fixture")
    q.repo.save(
        q.repo.get(app.id).model_copy(
            update={"materials_version": 1, "materials_fingerprint": "a" * 64}
        )
    )
    q.repo.db.commit()
    from types import SimpleNamespace

    monkeypatch.setattr(ui, "quality_status", lambda *_: {"outcome": "not_assessed"})
    monkeypatch.setattr(
        ui, "load_materials", lambda *_: (None, SimpleNamespace(cv_content="Synthetic CV"))
    )
    snapshot = {"application_id": app.id, "fields": [], "materials_version": 1}
    monkeypatch.setattr(
        ui,
        "current_review",
        lambda *_: (
            {
                "blockers": ["materials_quality_not_current"],
                "snapshot": snapshot,
                "approval_current": False,
            },
            False,
        ),
    )
    stage = {"stage": 4, "total": 7, "label": "Captured", "registered": False, "ready": False}
    monkeypatch.setattr(ui, "cv_progress", lambda *_: dict(stage))
    page.goto(server.origin + f"/application/{app.id}")
    bar = page.locator("progress")
    assert bar.get_attribute("value") == "4"
    assert page.locator("[data-progress-open]").is_hidden()
    stage.update(stage=7, label="CV ready for review", registered=True, ready=True)
    page.locator("[data-progress-label]").filter(has_text="CV ready for review").wait_for(
        timeout=12000
    )
    assert page.locator("[data-progress-open]").is_visible()
    assert "CV ready for review" in page.locator("[data-progress-label]").inner_text()
    assert page.url.endswith(f"/application/{app.id}")
    assert not attempts(q.repo, app.id)
    # The new endpoint must be inaccessible outside the authenticated session.
    assert (
        page.context.browser.new_context()
        .request.get(server.origin + f"/progress?ids={app.id}")
        .status
        == 403
    )
