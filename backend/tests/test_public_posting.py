"""Public vacancy verification must not depend on private application-form access."""

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_application_browser import page
from test_workday_recovery import DETAIL, PATH, URL, job

from hiringcafe_autoapply.services import destination_recovery, public_posting, workday_recovery
from hiringcafe_autoapply.services.application_browser import (
    Destination,
    assess_page,
    public_apply_link,
)
from hiringcafe_autoapply.services.orchestration import safe_write


def test_exact_workday_canonical_casing_flex_and_undated_discovery():
    vacancy = job()
    vacancy.working_arrangement = "hybrid"
    vacancy.location = "London, United Kingdom"
    vacancy.posted_at = None
    canonical = URL.replace("/wiley_careers/", "/WILEY_CAREERS/")
    data = copy.deepcopy(DETAIL)
    data["jobPostingInfo"].update(externalUrl=canonical, location="London, UK", remoteType="Flex")
    candidate = Destination(
        hiringcafe_id=vacancy.hiringcafe_id, url=URL, reference=URL, source="employer_job_board"
    )
    result = public_posting.verify(vacancy, candidate, get=lambda _: json.dumps(data))
    assert result["availability"] == "open"
    assert result["destination"] == canonical
    assert result["public_listing_source"] == "workday_public_api"
    assert not result["form_accessible"] and result["authentication"] == "unknown"
    assert result["fields"] == [] and result["native_submission_forms"] == []
    assert URL not in result["visited"]
    assert result["browser_blockers"] == ["application_form_unverified"]
    # Broad search matching stays strict; only the exact evidenced URL uses this path.
    assert (
        workday_recovery.verified_detail(
            vacancy,
            workday_recovery.BOARDS["wiley"],
            {"title": vacancy.title, "externalPath": PATH, "bulletFields": ["R2601526"]},
            data,
        )
        is None
    )


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Other role"},
        {"canApply": False},
        {"posted": False},
        {"externalUrl": "https://unrelated.example/job"},
        {"externalUrl": URL.replace("R2601526", "R9999999")},
        {"country": {"descriptor": "United States"}},
        {"remoteType": "Onsite"},
    ],
)
def test_exact_workday_metadata_still_rejects_wrong_or_closed_postings(change):
    candidate = Destination(
        hiringcafe_id="synthetic", url=URL, reference=URL, source="employer_job_board"
    )
    data = copy.deepcopy(DETAIL)
    data["jobPostingInfo"].update(change)
    assert public_posting.verify(job(), candidate, get=lambda _: json.dumps(data)) is None


def ashby():
    identifier = "12345678-abcd-1234-abcd-123456789abc"
    url = f"https://jobs.ashbyhq.com/faculty/{identifier}"
    vacancy = SimpleNamespace(
        hiringcafe_id="fixture",
        employer="Faculty",
        title="Data Scientist",
        location="London, England",
        working_arrangement="hybrid",
        requisition_verified=False,
        employer_requisition_id=None,
    )
    candidate = Destination(
        hiringcafe_id="fixture", url=url, reference=url, source="employer_job_board"
    )
    row = {
        "id": identifier,
        "title": vacancy.title,
        "location": "London",
        "workplaceType": "Hybrid",
        "isListed": True,
        "jobUrl": url,
        "applyUrl": url + "/application",
    }
    return vacancy, candidate, row


def test_ashby_exact_listed_public_posting_does_not_require_browser_navigation():
    vacancy, candidate, row = ashby()
    calls = []

    def get(url):
        calls.append(url)
        return json.dumps({"jobs": [row]})

    result = public_posting.verify(vacancy, candidate, get=get)
    assert calls == ["https://api.ashbyhq.com/posting-api/job-board/faculty"]
    assert result["availability"] == "open"
    assert result["public_listing_verified"] and not result["form_accessible"]
    assert result["fields"] == [] and result["authentication"] == "unknown"


@pytest.mark.parametrize(
    "change",
    [
        {"id": "other"},
        {"isListed": False},
        {"title": "Other role"},
        {"location": "Paris"},
        {"workplaceType": "Onsite"},
        {"applyUrl": "https://other.example/apply"},
    ],
)
def test_ashby_does_not_promote_wrong_or_unlisted_role(change):
    vacancy, candidate, row = ashby()
    assert (
        public_posting.verify(
            vacancy, candidate, get=lambda _: json.dumps({"jobs": [row | change]})
        )
        is None
    )


def test_sap_public_apply_action_confirms_only_public_vacancy():
    vacancy = SimpleNamespace(
        title="Support Engineer", employer="Example", employer_requisition_id="REQ42"
    )
    url = "https://jobs.example.com/job/Support-Engineer/15357-en_GB"
    target = "https://jobs.example.com/talentcommunity/apply/15357/?locale=en_GB"
    data = page(links=[{"label": "Apply now", "url": target}])
    result = assess_page(vacancy, data, url, 200, [])
    assert result["availability"] == "open" and result["public_listing_verified"]
    assert result["public_apply_url"] == target
    assert not result["form_accessible"] and result["fields"] == []
    assert result["browser_blockers"] == ["application_form_unverified"]
    for change in (
        {"auth": True},
        {"challenge": True},
        {"text": "This job is no longer available"},
    ):
        assert assess_page(vacancy, data | change, url, 200, [])["availability"] != "open"


@pytest.mark.parametrize(
    "target",
    [
        "https://jobs.example.com/talentcommunity/apply/999/?locale=en_GB",
        "https://jobs.example.com/talentcommunity/apply/15357/?token=private",
        "https://other.example/talentcommunity/apply/15357/?locale=en_GB",
        "https://jobs.example.com/careers",
    ],
)
def test_generic_apply_does_not_verify_other_jobs_sessions_or_generic_pages(target):
    assert (
        public_apply_link(
            "https://jobs.example.com/job/Role/15357-en_GB", [{"label": "Apply now", "url": target}]
        )
        is None
    )


def test_recorded_rate_limit_does_not_repeat_headless_verification(tmp_path, monkeypatch):
    app = SimpleNamespace(id=7)
    vacancy = SimpleNamespace(employer="Example")
    queue = SimpleNamespace(queue=lambda: [{"application": app, "vacancy": vacancy}])
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(destination_recovery, "selected_applications", lambda _: {7})
    monkeypatch.setattr(
        destination_recovery,
        "recover",
        lambda *_a, **_k: pytest.fail("Repeated a rate-limited check"),
    )
    safe_write(
        destination_recovery.candidate_path(tmp_path, 7), {"application_id": 7, "status": "pending"}
    )
    safe_write(
        tmp_path / "destination-attempts" / "7.json",
        {"rate_limited_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
    )
    assert destination_recovery.consume_candidates(queue, settings, limit=2) == (0, [])


def test_verifier_upgrade_retries_existing_failed_evidence_once(tmp_path, monkeypatch):
    from test_destination_recovery import view

    item = view(7, title="Support Engineer", description="Support users with software issues.")
    app = item["application"]
    queue = SimpleNamespace(
        queue=lambda: [item], repo=SimpleNamespace(get=lambda _: app), view=lambda _: item
    )
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    monkeypatch.setattr(destination_recovery, "selected_applications", lambda _: {7})
    calls = []
    monkeypatch.setattr(
        destination_recovery,
        "recover",
        lambda *_a, **_k: calls.append(1) or {"status": "employer_verification_inconclusive"},
    )
    candidate = {
        "hiringcafe_id": "job-7",
        "url": "https://jobs.example.com/7",
        "reference": "https://jobs.example.com/7",
        "source": "employer_careers",
        "redirect_hosts": [],
    }
    path = destination_recovery.candidate_path(tmp_path, 7)
    record = {
        "application_id": 7,
        "candidate": candidate,
        "identity": destination_recovery.recovery_identity(item["vacancy"]),
        "status": "employer_verification_inconclusive",
        "submitted_at": datetime.now(UTC).isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
    }
    safe_write(path, record)
    assert destination_recovery.consume_candidates(queue, settings, limit=2)[0] == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["candidate"] == candidate and saved["identity"] == record["identity"]
    assert saved["verification_version"] == destination_recovery.VERIFICATION_VERSION
    assert destination_recovery.consume_candidates(queue, settings, limit=2) == (0, [])
    assert calls == [1]
