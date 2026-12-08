"""Synthetic submission and transaction tests. No employer network is used."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.application_availability import (
    employer_observation,
    merge_availability,
)
from hiringcafe_autoapply.services.application_browser import save_observation, vacancy_identity
from hiringcafe_autoapply.services.application_history import export_tracker_update
from hiringcafe_autoapply.services.application_submission import (
    Confirmation,
    ScreeningAnswer,
    answer_valid,
    approve,
    attempts,
    execute,
    finish,
    mark_action,
    record_answer,
    reserve,
    reusable_uk_answer,
    review,
    saved_location_fit,
    submission_compatibility_blocker,
)
from hiringcafe_autoapply.services.greenhouse_submission import fill_approved_form
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
    QueueError,
)

DESTINATION = "https://jobs.greenhouse.io/example/jobs/1"


@pytest.fixture
def harness(monkeypatch, tmp_path):
    path = tmp_path / "applications.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(APPLICATION_SCHEMA)
    repo = ApplicationRepository(connection)
    job = Job(
        hiringcafe_id="synthetic", employer="Example", title="Engineer", discovery_source="public"
    )
    app = repo.create(job.hiringcafe_id, State.REVIEW, None)
    repo.save(app.model_copy(update={"materials_version": 1, "materials_fingerprint": "a" * 64}))
    connection.commit()
    queue = SimpleNamespace(repo=repo, vacancies=SimpleNamespace(resolve=lambda _: (job, [])))
    snapshot = {
        "application_id": app.id,
        "destination": DESTINATION,
        "platform": "greenhouse",
        "materials_version": 1,
        "materials_url": "https://docs.google.com/document/d/sample/edit",
        "fields": [{"id": "candidate", "value": "Synthetic Candidate"}],
    }

    def review(queue, app_id, *, manual=False):
        value = snapshot | {"materials_version": queue.repo.get(app_id).materials_version}
        if manual:
            value["submission_mode"] = "manual"
        return {"snapshot": value, "fingerprint": fingerprint(value), "blockers": []}

    monkeypatch.setattr("hiringcafe_autoapply.services.application_submission.review", review)
    try:
        yield queue, app.id, path, snapshot
    finally:
        connection.close()


def approve_current(queue, app_id, snapshot):
    digest = fingerprint(snapshot)
    return digest, approve(queue, app_id, digest, "Synthetic candidate approval")


def test_corrected_submission_requires_new_approval_and_allows_one_new_attempt(harness):
    from hiringcafe_autoapply.services.application_history import mark_not_applied

    queue, app_id, _, snapshot = harness
    queue.view = lambda app: {"vacancy": queue.vacancies.resolve(app.hiringcafe_id)[0]}
    digest, _ = approve_current(queue, app_id, snapshot)
    first, _ = reserve(queue, app_id, digest)
    mark_action(queue, app_id, first, digest)
    finish(queue, app_id, first, Confirmation(
        kind="synthetic_confirmation", reference="Synthetic mistaken receipt",
        observed_at=datetime.now(UTC),
    ))
    mark_not_applied(queue, app_id, "Synthetic candidate did not actually submit")
    assert queue.repo.get(app_id).materials_version == 1
    with pytest.raises(QueueError):
        reserve(queue, app_id, digest)
    queue.repo.save(queue.repo.get(app_id).model_copy(update={"state": State.REVIEW}))
    queue.repo.db.commit()
    digest, _ = approve_current(queue, app_id, snapshot)
    second, _ = reserve(queue, app_id, digest)
    assert first != second
    with pytest.raises(QueueError):
        reserve(queue, app_id, digest)


def test_manual_handoff_is_bound_and_must_reconcile_before_retry(harness):
    queue, app_id, _, snapshot = harness
    manual = snapshot | {"submission_mode": "manual"}
    digest = fingerprint(manual)
    approve(queue, app_id, digest, "Synthetic candidate approval", manual=True)
    with pytest.raises(QueueError):
        reserve(queue, app_id, digest)
    identifier, handoff = reserve(queue, app_id, digest, manual=True)
    assert handoff == manual
    assert attempts(queue.repo, app_id)[0]["action_at"]
    with pytest.raises(QueueError):
        reserve(queue, app_id, digest, manual=True)
    with pytest.raises(QueueError):
        finish(
            queue,
            app_id,
            identifier,
            Confirmation(
                kind="synthetic_confirmation", reference="fixture", observed_at=datetime.now(UTC)
            ),
            recovery=True,
        )
    result = finish(
        queue,
        app_id,
        identifier,
        Confirmation(
            kind="employer_reference",
            reference="offline receipt fixture",
            observed_at=datetime.now(UTC),
        ),
        recovery=True,
    )
    assert result["state"] == "confirmed_submitted"


class SyntheticGreenhouse:
    def submit(self, snapshot, before_action):
        api = pytest.importorskip("playwright.sync_api")
        edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
        if not edge.exists():
            pytest.skip("Local Edge is needed for the synthetic browser test")
        with api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            context = browser.new_context(offline=True, service_workers="block")
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            page.set_content("""
                <form><label for="candidate">Name</label>
                <input id="candidate" required><button>Submit application</button></form>
                <p role="status"></p>
                <script>
                document.querySelector('form').addEventListener('submit', event => {
                  event.preventDefault();
                  document.querySelector('[role=status]').textContent =
                    'Synthetic application received. Reference SYN-001';
                });
                </script>
            """)
            fill_approved_form(
                page.locator("form"),
                [{"label": "Name", "type": "text", "value": snapshot["fields"][0]["value"]}],
            )
            before_action()
            page.get_by_role("button", name="Submit application").click()
            api.expect(page.get_by_role("status")).to_have_text(
                "Synthetic application received. Reference SYN-001"
            )
            browser.close()
        return Confirmation(
            kind="synthetic_confirmation", reference="SYN-001", observed_at=datetime.now(UTC)
        )


def test_successful_offline_browser_submission_and_tracker_replay(harness):
    queue, app_id, _, snapshot = harness
    digest, approval = approve_current(queue, app_id, snapshot)
    assert approve(queue, app_id, digest, "Replay") == approval
    result = execute(queue, app_id, digest, SyntheticGreenhouse())
    assert result["state"] == "confirmed_submitted" and result["action_at"]
    assert result["evidence"]["reference"] == "SYN-001"
    app = queue.repo.get(app_id)
    tracker = export_tracker_update(queue, app)
    assert tracker == export_tracker_update(queue, app)
    assert tracker.confirmation_reference == "SYN-001"
    assert str(tracker.application_url) == DESTINATION and tracker.submitted_at
    assert tracker.materials_url and tracker.submission_route == "greenhouse"
    with pytest.raises(QueueError, match="existing submission attempt"):
        reserve(queue, app_id, digest)


@pytest.mark.parametrize("changed", ["missing", "materials", "destination", "screening"])
def test_reservation_requires_exact_current_candidate_approval(harness, changed):
    queue, app_id, _, snapshot = harness
    digest = fingerprint(snapshot)
    if changed != "missing":
        approve_current(queue, app_id, snapshot)
    if changed == "materials":
        with queue.repo.db:
            queue.repo.save(queue.repo.get(app_id).model_copy(update={"materials_version": 2}))
    elif changed == "destination":
        snapshot["destination"] = DESTINATION + "/other"
    elif changed == "screening":
        snapshot["fields"][0]["value"] = "Changed candidate data"
    with pytest.raises(QueueError, match="matching candidate approval"):
        reserve(queue, app_id, digest)
    assert attempts(queue.repo, app_id) == []


def test_concurrent_reservations_create_one_attempt(harness):
    queue, app_id, path, snapshot = harness
    digest, _ = approve_current(queue, app_id, snapshot)

    def start():
        with sqlite3.connect(path, timeout=10) as db:
            try:
                return reserve(SimpleNamespace(repo=ApplicationRepository(db)), app_id, digest)[0]
            except QueueError:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert len(set(results) - {None}) == 1
    assert len(attempts(queue.repo, app_id)) == 1


@pytest.mark.parametrize(
    ("mark", "raise_after", "expected"),
    [
        (False, True, "confirmed_failure"),
        (True, True, "submission_unverified"),
        (True, False, "submission_unverified"),
    ],
)
def test_failure_boundary_and_ambiguous_confirmation(harness, mark, raise_after, expected):
    queue, app_id, _, snapshot = harness
    digest, _ = approve_current(queue, app_id, snapshot)

    def submit(_, before_action):
        if mark:
            before_action()
        if raise_after:
            raise TimeoutError("Synthetic network interruption")
        return None

    result = execute(queue, app_id, digest, SimpleNamespace(submit=submit))
    assert result["state"] == expected
    assert bool(result["action_at"]) == mark
    assert queue.repo.get(app_id).approved_version is None


def test_action_marker_survives_interruption_until_reconciled(harness):
    queue, app_id, _, snapshot = harness
    digest, _ = approve_current(queue, app_id, snapshot)
    identifier, _ = reserve(queue, app_id, digest)
    mark_action(queue, app_id, identifier, digest)
    with pytest.raises(QueueError, match="existing submission attempt"):
        reserve(queue, app_id, digest)
    assert finish(queue, app_id, identifier, recovery=True)["state"] == "submission_unverified"
    proof = Confirmation(
        kind="acknowledgement_email",
        reference="synthetic-message-reference",
        observed_at=datetime.now(UTC),
    )
    received = finish(queue, app_id, identifier, proof, recovery=True)
    assert received["state"] == "confirmed_submitted"
    assert received == finish(queue, app_id, identifier, proof, recovery=True)


def test_invalid_or_unreviewed_screening_and_open_projection(harness):
    queue, app_id, _, _ = harness
    assert not answer_valid({"choices": ["Yes", "No"]}, "Maybe")
    assert not answer_valid({"type": "email"}, "fake email")
    answer = ScreeningAnswer(question_id="location_fit", value="declined", source="Candidate")
    assert record_answer(queue.repo, app_id, answer) == record_answer(queue.repo, app_id, answer)
    with pytest.raises(QueueError, match="application decision"):
        record_answer(queue.repo, app_id, answer.model_copy(update={"scope": "recurring"}))
    app = queue.repo.get(app_id)
    job, _ = queue.vacancies.resolve(app.hiringcafe_id)
    save_observation(
        queue.repo,
        app_id,
        {
            "vacancy_fingerprint": vacancy_identity(job),
            "availability": "open",
            "form_accessible": False,
            "authentication": "required",
            "title_matches": True,
            "employer_matches": True,
        },
    )
    observation = employer_observation(queue.repo, app, job, datetime.now(UTC))
    assert merge_availability(job, observation).availability == "open"
    assert job.availability == "unknown"


def test_automatic_submission_still_requires_compatible_public_form():
    observation = {"availability": "open", "form_accessible": False, "authentication": "required"}
    assert submission_compatibility_blocker(observation) == (
        "automatic_submission_compatibility_unverified"
    )
    compatible = {"availability": "open", "form_accessible": True, "authentication": "not_observed"}
    assert submission_compatibility_blocker(compatible) is None


def test_preflight_leaves_required_eligibility_and_optional_marketing_unfilled():
    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        repo = ApplicationRepository(db)
        job = Job(
            hiringcafe_id="example", employer="Example", title="Engineer", discovery_source="public"
        )
        app = repo.create(job.hiringcafe_id, State.REVIEW, None)
        db.commit()
        work = "browser-" + "1" * 20
        consent = "browser-" + "2" * 20
        fields = [
            {
                "id": work,
                "type": "combobox",
                "label": "Are you authorised to work?",
                "category": "personal_confirmation",
                "requirement": "required",
                "choices": ["Yes", "No"],
            },
            {
                "id": consent,
                "type": "checkbox",
                "label": "Receive marketing email",
                "category": "personal_confirmation",
                "requirement": "optional",
                "choices": [],
            },
        ]
        save_observation(
            repo,
            app.id,
            {
                "availability": "open",
                "destination": DESTINATION,
                "destination_fingerprint": fingerprint(DESTINATION),
                "platform": "greenhouse",
                "native_submission_forms": [{"fingerprint": "action"}],
                "fields": fields,
            },
        )
        queue = SimpleNamespace(
            repo=repo,
            candidates=SimpleNamespace(fingerprint=None),
            view=lambda _: {
                "vacancy": job.model_copy(update={"availability": "open"}),
                "issues": ["submission_history_unknown"],
                "effective_score": None,
                "employer_availability": {"availability": "open"},
            },
        )
        record_answer(repo, app.id, ScreeningAnswer(question_id=work, value="Maybe", source="Test"))
        record_answer(
            repo, app.id, ScreeningAnswer(question_id=consent, value="Yes", source="Test")
        )
        result = review(queue, app.id)
        assert f"invalid_screening_answer:{work}" in result["blockers"]
        assert f"required_field_unresolved:{work}" in result["blockers"]
        assert "submission_history_unknown" in result["blockers"]
        assert all(row["value"] is None for row in result["snapshot"]["fields"])


def test_invalid_preparation_record_is_blocked_without_rewriting_history(monkeypatch):
    from pydantic import ValidationError

    from hiringcafe_autoapply.models.application import PreparationRequest
    from hiringcafe_autoapply.services import application_submission as module

    def invalid_request(*args):
        PreparationRequest.model_validate({})

    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        repo = ApplicationRepository(db)
        job = Job(hiringcafe_id="legacy", employer="Example", title="Engineer",
                  discovery_source="public")
        app = repo.create(job.hiringcafe_id, State.WITHDRAWN, None)
        app = app.model_copy(update={"materials_version": 1})
        repo.save(app)
        db.commit()
        queue = SimpleNamespace(
            repo=repo, candidates=SimpleNamespace(fingerprint=None),
            load_request=invalid_request,
            view=lambda _: {"vacancy": job, "issues": [], "effective_score": 80,
                            "employer_availability": None},
        )
        monkeypatch.setattr(module, "quality_status", lambda *a: {"outcome": "passed"})
        monkeypatch.setattr(module, "load_materials",
                            lambda *a: (None, SimpleNamespace(source_request_id="legacy")))
        with pytest.raises(ValidationError):
            invalid_request()
        result = module.preflight(queue, app.id)
        assert "preparation_record_requires_revalidation" in result["blockers"]
        assert result["snapshot"]["materials_url"] is None
        assert not result["approval_current"] and not result["ready_for_execution"]
        assert repo.get(app.id) == app
        assert attempts(repo, app.id) == []


def test_saved_location_preferences_are_exact_and_override_respecting():
    recorded = {
        "base_location": {"value": "London, UK", "scope": "recurring", "category": "location"},
        "accepted_work_arrangements": {
            "value": "London hybrid and UK remote",
            "scope": "recurring",
            "category": "remote_preferences",
        },
        "uk_remote_employment_eligible": {
            "value": "Yes",
            "scope": "recurring",
            "category": "work_authorisation",
        },
    }

    def job(location, arrangement):
        return SimpleNamespace(location=location, working_arrangement=arrangement)

    assert saved_location_fit(job("London, England, United Kingdom", "hybrid"), recorded)
    assert saved_location_fit(job("United Kingdom", "remote"), recorded)
    assert not saved_location_fit(job("London", "onsite"), recorded)
    assert not saved_location_fit(job("London, Ontario, Canada", "hybrid"), recorded)
    assert not saved_location_fit(job("London or Manchester", "hybrid"), recorded)
    assert not saved_location_fit(job("United Kingdom", "hybrid"), recorded)
    assert not saved_location_fit(
        job("United Kingdom", "remote"),
        {k: v for k, v in recorded.items() if k != "uk_remote_employment_eligible"},
    )
    assert not saved_location_fit(
        job("London", "hybrid"), recorded | {"location_fit": {"value": "declined"}}
    )


def test_reuse_only_explicit_recurring_facts_and_exact_questions():
    recorded = {
        "uk_work_authorisation": {
            "value": "Yes",
            "scope": "recurring",
            "category": "work_authorisation",
        },
        "address_town_city": {
            "value": "Example City",
            "scope": "recurring",
            "category": "location",
        },
        "notice_period": {"value": "4 weeks", "scope": "application", "category": "notice_period"},
    }
    assert (
        reusable_uk_answer(
            {"label": "Do you have the Right to Work (RTW) in the UK?", "type": "radio"}, recorded
        )["value"]
        == "Yes"
    )
    assert (
        reusable_uk_answer({"label": "Town or city", "type": "text"}, recorded)["value"]
        == "Example City"
    )
    assert not reusable_uk_answer({"label": "Notice Period", "type": "text"}, recorded)
    assert not reusable_uk_answer({"label": "Salary Expectations", "type": "text"}, recorded)
    assert not reusable_uk_answer(
        {"label": "Allow us to process your personal information", "type": "checkbox"}, recorded
    )
    assert not reusable_uk_answer(
        {"label": "Town or city of previous employer", "type": "text"}, recorded
    )


def test_named_pdf_upload_preserves_exact_approved_bytes(tmp_path):
    import hashlib
    from unittest.mock import Mock

    from hiringcafe_autoapply.services.native_cv import cv_pdf_filename, cv_title

    name = cv_title("Example Candidate", "Grip", "Part-Time Security and Compliance Associate")
    assert name == "Example Candidate CV - Grip - Security and Compliance Associate"
    filename = cv_pdf_filename(
        "Example Candidate", "Grip", "Part-Time Security and Compliance Associate"
    )
    assert filename == name + ".pdf"
    assert (
        cv_title("Example Candidate", "Grip", "Engineer (Full-time)")
        == "Example Candidate CV - Grip - Engineer"
    )
    pdf = tmp_path / "cv.pdf"
    content = b"%PDF-1.7 synthetic test"
    pdf.write_bytes(content)
    field = Mock()
    field.count.return_value = 1
    form = Mock()
    form.get_by_label.return_value = field
    rows = [{"label": "CV", "type": "file", "category": "cv", "value": str(pdf)}]
    upload = {"filename": filename, "sha256": hashlib.sha256(content).hexdigest()}
    fill_approved_form(form, rows, cv_upload=upload)
    field.set_input_files.assert_called_once_with(
        {"name": filename, "mimeType": "application/pdf", "buffer": content}
    )
    pdf.write_bytes(b"%PDF-1.7 altered")
    with pytest.raises(QueueError, match="changed"):
        fill_approved_form(form, rows, cv_upload=upload)
