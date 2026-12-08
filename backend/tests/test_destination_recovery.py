from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services.destination_recovery import (
    attempt_record,
    duplicate_key,
    employer_url,
    recovery_plan,
    verification_progress,
)


def view(identifier, employer="Example", title="QA Engineer", description="Testing"):
    return {
        "application": SimpleNamespace(
            id=identifier, state=State.QUEUED, history_status="unknown", manual_priority=None
        ),
        "vacancy": SimpleNamespace(
            employer=employer,
            title=title,
            location="London",
            posted_at="2026-11-30",
            description=description,
            hiringcafe_id=f"job-{identifier}",
            availability="unknown",
            application_url="https://hiringcafe.com/job/example",
            hiringcafe_url="https://hiringcafe.com/job/example",
        ),
        "issues": [],
        "effective_score": 80,
        "employer_availability": None,
    }


def test_board_links_are_not_employer_destinations():
    assert employer_url("https://hiringcafe.com/job/example") is None
    assert employer_url("http://example.com/job") is None
    assert employer_url("https://example.com/job") == "https://example.com/job"


def test_workday_rate_limit_is_not_an_identity_mismatch(tmp_path, monkeypatch):
    row = view(7)
    repo = SimpleNamespace(get=lambda app_id: row["application"])
    queue = SimpleNamespace(view=lambda app: row, repo=repo)
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    observation = {
        "observed_at": "2026-12-07T15:54:36+00:00",
        "http_status": 429,
        "platform": "workday",
        "availability": "open",
        "form_accessible": False,
        "browser_blockers": ["captcha_or_access_challenge", "vacancy_identity_unverified"],
    }
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.latest_observation",
        lambda *args: observation,
    )
    status = verification_progress(queue, settings, 7, set())
    assert status["phase"] == "rate_limited"
    assert "Workday limited" in status["message"]
    assert "review any prepared CV" in status["message"]
    assert status["next_attempt_at"] == "2026-12-08T15:54:36+00:00"
    assert not observation["form_accessible"]

    observation.update(http_status=200, browser_blockers=["vacancy_identity_unverified"])
    assert verification_progress(queue, settings, 7, set())["phase"] == "identity_mismatch"


def test_recovery_escalates_after_three_failures_but_accepts_candidate_handoff(
    tmp_path, monkeypatch
):
    row = view(7)
    repo = SimpleNamespace(get=lambda app_id: row["application"])
    queue = SimpleNamespace(queue=lambda: [row], view=lambda app: row, repo=repo)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspection_target", lambda *args: None
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.latest_observation",
        lambda *args: None,
    )
    offer = recovery_plan(queue, tmp_path, 1)["offers"][0]
    for _ in range(3):
        attempt_record(tmp_path, offer, "no_verified_destination")
    plan = recovery_plan(queue, tmp_path, 1)
    assert plan["offers"] == []
    assert plan["counts"]["manual_review_required"] == 1
    assert recovery_plan(queue, tmp_path, 1, include_candidate_pending=True)["offers"]
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    assert verification_progress(queue, settings, 7, set())["phase"] == "manual_review"
    row["vacancy"].title = "Different vacancy"
    assert verification_progress(queue, settings, 7, set())["phase"] != "manual_review"
    changed = offer | {"title": "Different vacancy"}
    attempt_record(tmp_path, changed, "no_verified_destination")
    assert recovery_plan(queue, tmp_path, 1)["offers"]


def test_failed_employer_rechecks_escalate_and_stop_automatic_retries(tmp_path, monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta

    from hiringcafe_autoapply.services.application_browser import Destination
    from hiringcafe_autoapply.services.destination_recovery import (
        consume_candidates,
        recovery_identity,
    )

    item = view(7)
    item["application"].hiringcafe_id = "job-7"
    repo = SimpleNamespace(get=lambda app_id: item["application"])
    queue = SimpleNamespace(
        queue=lambda: [item], view=lambda app: item, repo=repo, now=datetime.now(UTC)
    )
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    candidate = Destination(
        hiringcafe_id="job-7",
        url="https://example.com/jobs/7",
        reference="https://example.com/jobs/7",
        source="employer_careers",
    )
    directory = tmp_path / "candidate-destinations"
    directory.mkdir()
    record = {
        "status": "pending",
        "recheck": True,
        "submitted_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "not_before": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        "application_id": 7,
        "identity": recovery_identity(item["vacancy"]),
        "candidate": candidate.model_dump(mode="json"),
    }
    (directory / "7.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.latest_observation", lambda *args: None
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.local_hq.active_claim", lambda *args: False)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.recovery_plan",
        lambda *args, **kwargs: {"offers": [{"application_id": 7}]},
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.orchestration.inspect_target", lambda *args: None
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.save_observation", lambda *args: None
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.vacancy_identity", lambda *args: "fp"
    )
    observation = {
        "availability": "open",
        "form_accessible": False,
        "title_matches": True,
        "employer_matches": True,
        "authentication": "not_observed",
        "requisition": "unverified",
        "fields": [],
        "fingerprint": "form",
        "observed_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    }
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.application_browser.latest_observation",
        lambda *args: observation,
    )
    offer = {
        "application_id": 7,
        "hiringcafe_id": "job-7",
        "employer": "Example",
        "title": "QA Engineer",
    }
    for _ in range(2):
        attempt_record(tmp_path, offer, "employer_verification_inconclusive")
    assert consume_candidates(queue, settings, limit=1)[1] == [
        {"application_id": 7, "status": "employer_verification_inconclusive"}
    ]
    attempts = json.loads((tmp_path / "destination-attempts" / "7.json").read_text())
    assert attempts["failed_attempts"] == 3
    assert consume_candidates(queue, settings, limit=1)[1] == [
        {"application_id": 7, "status": "manual_review_required"}
    ]
    assert verification_progress(queue, settings, 7, set())["phase"] == "manual_review"


def test_duplicate_key_requires_complete_metadata():
    first = view(1)["vacancy"]
    second = view(2)["vacancy"]
    assert duplicate_key(first) == duplicate_key(second)
    second.description = None
    assert duplicate_key(second) is None


def test_plan_skips_ambiguous_protected_and_incomplete_and_rotates(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.protected",
        lambda employer: employer == "Example excluded employer",
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspection_target", lambda *args: None
    )
    views = [
        view(1),
        view(2),
        view(3, "Example excluded employer"),
        view(4, title="Support Engineer"),
        view(5, title="Data Engineer"),
        view(6, title="Junior Developer", description=None),
    ]
    queue = SimpleNamespace(queue=lambda: views)
    plan = recovery_plan(queue, tmp_path, 1)
    assert plan["potential_duplicate_groups"] == [[1, 2]]
    assert plan["counts"]["identity_review"] == 2
    assert plan["counts"]["missing_description"] == 1
    assert plan["offers"][0]["application_id"] == 4
    assert plan["offers"][0]["public_application_url_hint"] is None
    assert recovery_plan(queue, tmp_path, 1, selected_ids={5})["offers"][0]["application_id"] == 5
    attempt_record(tmp_path, plan["offers"][0], "no_verified_destination")
    assert recovery_plan(queue, tmp_path, 1)["offers"][0]["application_id"] == 5


def test_inspection_queue_retries_observed_forms_without_relaxing_guards(tmp_path, monkeypatch):
    from hiringcafe_autoapply.services import orchestration

    rows = [view(i, title=f"Role {i}") for i in range(1, 7)]
    for row in rows:
        row["employer_availability"] = {"availability": "open", "form_accessible": False}
    rows[1]["application"].history_status = "submission_unverified"
    rows[2]["issues"] = ["history_duplicate_review"]
    rows[3]["vacancy"].availability = "closed"
    queue = SimpleNamespace(queue=lambda: rows, repo=object())
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.selected_applications", lambda q: {1}
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.local_hq.active_claim", lambda q, app_id: app_id == 5
    )
    monkeypatch.setattr(orchestration, "latest_observation", lambda *args: {})
    # Application 6 is still cooling down; inspection_target owns that gate.
    monkeypatch.setattr(
        orchestration, "inspection_target", lambda q, d, app, job: None if app.id == 6 else object()
    )
    assert recovery_plan(queue, tmp_path)["offers"] == []
    eligible = orchestration.inspection_queue(queue, tmp_path, discovery_failed=False)
    assert [row["application"].id for row in eligible] == [1]


def test_recover_only_stages_verified_open_destination(tmp_path, monkeypatch):
    import json
    from contextlib import contextmanager

    from hiringcafe_autoapply.services.application_browser import Destination
    from hiringcafe_autoapply.services.destination_recovery import recover

    item = view(4, title="Support Engineer")
    queue = SimpleNamespace(
        queue=lambda: [item],
        view=lambda app: item,
        repo=SimpleNamespace(get=lambda identifier: item["application"]),
    )

    @contextmanager
    def opened(settings):
        yield queue

    monkeypatch.setattr("hiringcafe_autoapply.services.destination_recovery.open_queue", opened)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspection_target", lambda *args: None
    )
    outcome = {
        "title_matches": True,
        "employer_matches": True,
        "requisition": "unverified",
        "availability": "unknown",
        "form_accessible": False,
        "authentication": "not_observed",
    }
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspect_browser",
        lambda *args, **kw: outcome,
    )
    candidate = Destination(
        hiringcafe_id="job-4",
        url="https://example.com/jobs/4",
        reference="https://example.com/jobs/4",
        source="employer_careers",
    )
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    assert recover(settings, 4, candidate)["status"] == "employer_verification_inconclusive"
    assert not (tmp_path / "destinations" / "4.json").exists()
    outcome.update(
        availability="open",
        public_listing_verified=True,
        browser_blockers=["manual_authentication_required"],
    )
    assert recover(settings, 4, candidate)["status"] == "manual_review_required"
    attempts = json.loads((tmp_path / "destination-attempts" / "4.json").read_text())
    assert attempts["status"] == "manual_review_required"
    assert recovery_plan(queue, tmp_path, 1)["counts"]["manual_review_required"] == 1
    assert verification_progress(
        queue, SimpleNamespace(orchestration_directory=tmp_path), 4, set()
    )["phase"] == "manual_review"
    outcome["browser_blockers"] = []
    outcome.update(
        availability="open",
        public_listing_verified=True,
        destination="https://example.com/jobs/4",
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.recovery_plan",
        lambda *args, **kwargs: {"offers": [{
            "application_id": 4, "hiringcafe_id": "job-4",
            "employer": "Example", "title": "Support Engineer",
        }]},
    )
    assert recover(settings, 4, candidate)["status"] == "public_listing_verified_form_pending"
    attempts = json.loads((tmp_path / "destination-attempts" / "4.json").read_text())
    assert attempts["failed_attempts"] == 3
    outcome.update(availability="open", form_accessible=True)
    assert recover(settings, 4, candidate)["status"] == "verified_handoff_staged"
    attempts = json.loads((tmp_path / "destination-attempts" / "4.json").read_text())
    assert attempts["failed_attempts"] == 0
    assert (tmp_path / "destinations" / "4.json").is_file()


def test_public_listing_verification_still_checks_login_gated_apply_route(
    tmp_path, monkeypatch
):
    import json
    from contextlib import contextmanager

    from hiringcafe_autoapply.services.application_browser import Destination
    from hiringcafe_autoapply.services.destination_recovery import recover

    item = view(4, title="Support Engineer")
    queue = SimpleNamespace(
        queue=lambda: [item],
        view=lambda app: item,
        repo=SimpleNamespace(get=lambda identifier: item["application"]),
    )

    @contextmanager
    def opened(settings):
        yield queue

    listing = {
        "destination": "https://jobs.example.com/jobs/4",
        "destination_fingerprint": "public-posting",
        "platform": "workday",
        "http_status": 200,
        "availability": "open",
        "form_accessible": False,
        "authentication": "unknown",
        "title_matches": True,
        "employer_matches": True,
        "requisition": "matches",
        "public_listing_verified": True,
        "browser_blockers": ["application_form_unverified"],
        "visited": ["https://api.example.com/postings/4"],
    }
    form = {
        "destination": "https://jobs.example.com/jobs/4/easy-apply/login",
        "http_status": 200,
        "availability": "unknown",
        "form_accessible": False,
        "authentication": "required",
        "title_matches": False,
        "employer_matches": False,
        "requisition": "unverified",
        "browser_blockers": ["manual_authentication_required"],
        "visited": ["https://jobs.example.com/jobs/4", "https://jobs.example.com/login"],
    }
    calls = []
    monkeypatch.setattr("hiringcafe_autoapply.services.destination_recovery.open_queue", opened)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspection_target", lambda *args: None
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.public_posting.verify", lambda *args: listing.copy()
    )

    def inspect(*args, **kwargs):
        calls.append((args, kwargs))
        return form

    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspect_browser", inspect
    )
    candidate = Destination(
        hiringcafe_id="job-4",
        url="https://jobs.example.com/jobs/4",
        reference="https://jobs.example.com/jobs/4",
        source="employer_careers",
    )
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    assert recover(settings, 4, candidate)["status"] == "manual_review_required"
    assert len(calls) == 1
    saved = json.loads((tmp_path / "destination-attempts" / "4.json").read_text())
    assert saved["status"] == "manual_review_required"
    assert not (tmp_path / "destinations" / "4.json").exists()
    assert recovery_plan(queue, tmp_path, 1)["offers"] == []


def test_recover_rejects_board_link_and_wrong_id(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import pytest

    from hiringcafe_autoapply.services.application_browser import Destination
    from hiringcafe_autoapply.services.destination_recovery import recover
    from hiringcafe_autoapply.storage.application_repository import QueueError

    item = view(4, title="Support Engineer")
    queue = SimpleNamespace(queue=lambda: [item])

    @contextmanager
    def opened(settings):
        yield queue

    monkeypatch.setattr("hiringcafe_autoapply.services.destination_recovery.open_queue", opened)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.destination_recovery.inspection_target", lambda *args: None
    )
    candidate = Destination(
        hiringcafe_id="job-5",
        url="https://example.com/jobs/4",
        reference="https://example.com/jobs/4",
        source="employer_careers",
    )
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    with pytest.raises(QueueError, match="another vacancy"):
        recover(settings, 4, candidate)
    candidate = Destination(
        hiringcafe_id="job-4",
        url="https://hiringcafe.com/job/example",
        reference="https://example.com/jobs/4",
        source="employer_careers",
    )
    with pytest.raises(QueueError, match="not an employer"):
        recover(settings, 4, candidate)
    assert not (tmp_path / "destinations").exists()


def test_requisition_hints_are_explicit_and_not_identity_verification():
    from hiringcafe_autoapply.services.destination_recovery import requisition_hint

    job = view(1)["vacancy"]
    job.description = "Location: London\nJob ID:\nR0141538\nDate Posted: 2026-11-26"
    assert requisition_hint(job) == {
        "value": "R0141538",
        "source": "provider_description_unverified",
    }
    job.description = "Location: London Job ID: R0141538 Date Posted: 2026-11-26"
    assert requisition_hint(job) == {
        "value": "R0141538",
        "source": "provider_description_unverified",
    }
    job.description = "Job ID: R0141538"
    job.description += "\nRequisition ID: R9999999"
    assert requisition_hint(job) is None
    job.description = "Our company number is 123456. Experience 2026."
    assert requisition_hint(job) is None
    job.requisition_verified = True
    job.employer_requisition_id = "REQ-1234"
    assert requisition_hint(job) == {"value": "REQ-1234", "source": "verified_local"}


def test_only_explicit_direct_employer_action_is_accepted():
    from hiringcafe_autoapply.services.destination_recovery import DirectEmployerLink

    parser = DirectEmployerLink()
    parser.feed(
        '<a href="https://example.com/about">Company website</a>'
        '<a href="https://hiringcafe.com/job/fixture">Apply directly on employer site</a>'
        '<a href="https://jobs.example.com/42"><span>Apply directly on employer site</span></a>'
    )
    assert parser.links == {"https://jobs.example.com/42"}


@pytest.mark.parametrize("case", ["popup", "navigation", "wrong_title", "restricted"])
def test_rendered_apply_button_captures_destination_without_employer_request(monkeypatch, case):
    from pathlib import Path

    from hiringcafe_autoapply.services import destination_recovery as recovery

    api = pytest.importorskip("playwright.sync_api")
    if not Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe").exists():
        pytest.skip("Local Microsoft Edge is required")
    source = "https://hiringcafe.com/job/support-engineer-example-x"
    target = "https://example.bamboohr.com/careers/42"
    title = "Different Engineer" if case == "wrong_title" else "Support Engineer"
    action = (
        f"window.open('{target}','_blank')"
        if case == "popup" else f"location.href='{target}'"
    )
    markup = (
        f"<main><h1>{title}</h1><p>Example</p>"
        f'<button onclick="{action}">Apply directly on employer&#39;s site</button></main>'
    )
    passed = []

    def deliver(route, **_):
        passed.append((route.request.method, route.request.url))
        assert route.request.url == source
        route.fulfill(
            status=403 if case == "restricted" else 200,
            content_type="text/html", body=markup,
        )

    monkeypatch.setattr(api.Route, "continue_", deliver)
    import socket

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *_args, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))]
    )
    job = SimpleNamespace(hiringcafe_id="x", title="Support Engineer", employer="Example")
    result = recovery.hiringcafe_button_destination(job, source)
    assert passed == [("GET", source)]
    if case in {"popup", "navigation"}:
        assert result == {"status": "direct_destination", "url": target}
    else:
        assert result["status"] in {"source_identity_unavailable", "source_access_restricted"}
