from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.employer_feed_recovery import adapter_for, batch
from hiringcafe_autoapply.services.orchestration import read_json
from hiringcafe_autoapply.storage.application_repository import QueueError

STAMP = datetime(2026, 12, 1, tzinfo=UTC)
DEST = {
    "hiringcafe_id": "fixture",
    "url": "https://jobs.example.com/job/1",
    "reference": "https://jobs.example.com/job/1",
    "source": "employer_job_board",
}


def plan(_):
    return {
        "backlog": 5,
        "mapped": [{"application_id": i, "provider": "ashby"} for i in (1, 2, 3)],
        "unmapped": 2,
    }


def test_known_mappings_only():
    assert adapter_for("Nous") == "ashby"
    assert adapter_for("Pigment") == "lever"
    assert adapter_for("Allego") == "greenhouse"
    assert adapter_for("Unknown") is None


def test_public_feed_budget_is_bounded_and_independent_of_research(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    calls = []

    def find(_, app, provider):
        calls.append(app)
        return {"status": "no_exact_public_match"}, "digest"

    first = batch(settings, timestamp=STAMP, plan=plan, find=find)
    assert first["attempted"] == 2 and first["unmapped"] == 2
    assert calls == [1, 2] and first["budget"] == "local_public_feed"
    assert (
        batch(settings, timestamp=STAMP + timedelta(minutes=1), plan=plan, find=find)["status"]
        == "not_due"
    )
    second = batch(settings, timestamp=STAMP + timedelta(minutes=5), plan=plan, find=find)
    assert second["attempted"] == 1 and calls == [1, 2, 3]
    assert second["cooldown_skipped"] == 2
    assert not (tmp_path / "employer-recovery-budget" / "reservations.json").exists()


def test_candidate_requires_existing_verifier_and_expected_identity(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)

    def find(*_):
        return {"status": "exact_public_candidate", "destination": DEST}, "snapshot"

    def stage(_, app, candidate, *, expected_identity):
        assert expected_identity == "snapshot"
        assert candidate.hiringcafe_id == "fixture"
        return {"status": "verified_handoff_staged"}

    result = batch(settings, limit=1, timestamp=STAMP, plan=plan, find=find, stage=stage)
    assert result["staged"] == 1
    assert read_json(tmp_path / "employer-feed-recovery" / "latest.json") == result


def test_rate_limit_stops_shared_batch(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    calls = []

    def find(_, app, provider):
        calls.append(app)
        raise QueueError("Public employer endpoint HTTP 429")

    result = batch(settings, timestamp=STAMP, plan=plan, find=find)
    assert result["status"] == "provider_blocked" and calls == [1]
    assert result["next_due"] == (STAMP + timedelta(hours=24)).isoformat()
    assert result["staged"] == 0


def test_no_mapped_employers_never_call_provider(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    result = batch(
        settings,
        timestamp=STAMP,
        plan=lambda _: {"backlog": 7, "mapped": [], "unmapped": 7},
        find=lambda *_: pytest.fail("Unexpected network call"),
    )
    assert result["attempted"] == 0 and result["unmapped"] == 7


def test_invalid_budget_rejected(tmp_path):
    with pytest.raises(ValueError, match="budget"):
        batch(SimpleNamespace(orchestration_directory=tmp_path), limit=3)


def test_inconclusive_candidate_cools_down_for_one_day(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    calls = []

    def only(_):
        return {"backlog": 1, "mapped": [{"application_id": 1, "provider": "lever"}], "unmapped": 0}

    def find(_, app, provider):
        calls.append(app)
        return {"status": "no_exact_public_match"}, "digest"

    assert batch(settings, timestamp=STAMP, plan=only, find=find)["attempted"] == 1
    second = batch(settings, timestamp=STAMP + timedelta(hours=1), plan=only, find=find)
    assert second["attempted"] == 0 and second["cooldown_skipped"] == 1
    assert calls == [1]
    assert (
        batch(settings, timestamp=STAMP + timedelta(days=1), plan=only, find=find)["attempted"] == 1
    )


def test_explicit_selection_precedes_unselected_feed_work(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    calls = []

    def find(_, app, provider):
        calls.append(app)
        return {"status": "no_exact_public_match"}, "digest"

    batch(
        settings,
        limit=1,
        timestamp=STAMP,
        plan=lambda _: {
            "backlog": 2,
            "mapped": [
                {"application_id": 1, "provider": "ashby"},
                {"application_id": 2, "provider": "ashby", "selected": True},
            ],
            "unmapped": 0,
        },
        find=find,
    )
    assert calls == [2]


def test_unselected_vacancies_receive_bounded_public_feed_recovery(tmp_path):
    settings = SimpleNamespace(orchestration_directory=tmp_path)
    result = batch(
        settings,
        timestamp=STAMP,
        plan=lambda _: {
            "backlog": 1,
            "mapped": [{"application_id": 1, "provider": "ashby", "selected": False}],
            "unmapped": 0,
        },
        find=lambda *_: ({"status": "no_exact_public_match"}, "digest"),
    )
    assert result["attempted"] == 1
    assert result["budget"] == "local_public_feed"
