from contextlib import closing
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.models.job import Job
from hiringcafe_autoapply.services.recruitment import (
    INBOX_KEY,
    INBOX_TITLE,
    RecruitmentWindow,
    coverage_needs_attention,
    hosted_inbox,
    import_window,
    monitor_status,
)
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
    QueueError,
)
from hiringcafe_autoapply.storage.database import open_database


def bundle(records=(), coverage="targeted", start="2025-01-01", end="2025-01-03"):
    return {
        "version": 1,
        "source": "gmail",
        "window_start": f"{start}T00:00:00Z",
        "window_end": f"{end}T00:00:00Z",
        "coverage": coverage,
        "records": list(records),
    }


def event(locator, status, **identity):
    return {
        "locator": locator,
        "status": status,
        "message_at": "2025-01-02T00:00:00Z",
        **({"employer": "Example Labs", "role": "Support Engineer"} | identity),
    }


def test_recruitment_monitor_is_metadata_only_and_replays(tmp_path):
    events = [
        event("abcdef01", "acknowledged", hiringcafe_id="test-vacancy"),
        event("abcdef02", "assessment"),
        event("abcdef03", "interview", hiringcafe_id="test-vacancy"),
        event("abcdef04", "rejected", employer="Other Labs"),
    ]
    job = Job(
        hiringcafe_id="test-vacancy",
        discovery_source="public",
        employer="Example Labs",
        title="Support Engineer",
    )
    with closing(open_database(tmp_path / "app.sqlite3", schema=APPLICATION_SCHEMA)) as db:
        repo = ApplicationRepository(db)
        before = repo.create(job.hiringcafe_id, State.QUEUED, None)
        db.commit()
        first = import_window(repo, RecruitmentWindow.model_validate(bundle(events)))
        assert first["inserted"] == 4 and not coverage_needs_attention([first])
        assert (
            import_window(repo, RecruitmentWindow.model_validate(bundle(reversed(events))))[
                "status"
            ]
            == "replay"
        )
        changed = event("abcdef01", "rejected", hiringcafe_id="test-vacancy")
        assert (
            import_window(repo, RecruitmentWindow.model_validate(bundle([changed])))["conflicts"]
            == 1
        )
        partial = import_window(
            repo, RecruitmentWindow.model_validate(bundle(coverage="unavailable", end="2025-01-06"))
        )
        assert coverage_needs_attention([partial])
        import_window(
            repo, RecruitmentWindow.model_validate(bundle(start="2025-01-05", end="2025-01-07"))
        )
        status = monitor_status(repo, SimpleNamespace(resolve=lambda _: (job, ())))
        assert status["targeted_contiguous_through"] == "2025-01-03T00:00:00+00:00"
        assert [row["review_required"] for row in status["events"]] == [False, True, False]
        assert status["unmatched_events"] == [{"message_id": "abcdef04", "event": "rejected"}]
        assert repo.get(before.id) == before


@pytest.mark.parametrize(
    "record",
    [
        event("abcdef01", "interview", body="private text"),
        event("abcdef01", "interview") | {"message_at": "2025-01-03T00:00:00Z"},
    ],
)
def test_recruitment_rejects_raw_mail_or_out_of_window_records(record):
    with pytest.raises(ValidationError):
        RecruitmentWindow.model_validate(bundle([record]))


def test_hosted_recruitment_reads_only_the_reserved_private_inbox(tmp_path):
    import json

    with closing(open_database(tmp_path / "app.sqlite3", schema=APPLICATION_SCHEMA)) as db:
        repo = ApplicationRepository(db)
        settings = SimpleNamespace(recruitment_inbox_document_id="wrong")
        with db:
            db.execute("INSERT INTO bridge_operations VALUES (?,?)", (INBOX_KEY, "inbox"))
        with pytest.raises(QueueError, match="reservation"):
            hosted_inbox(repo, settings, None)
        settings.recruitment_inbox_document_id = "inbox"
        client = SimpleNamespace(
            private=lambda *args, **kwargs: {"name": INBOX_TITLE},
            text=lambda _id: json.dumps({"version": 1, "windows": [bundle()]}),
        )
        (result,) = hosted_inbox(repo, settings, client)
        assert result["status"] == "imported"
        assert hosted_inbox(repo, settings, client) == [
            {
                "status": "replay", "coverage": "targeted",
                "window_start": "2025-01-01T00:00:00+00:00",
                "window_end": "2025-01-03T00:00:00+00:00",
            }
        ]


def test_targeted_rescan_covers_old_samples_but_not_gaps():
    sample = bundle(coverage="sample", start="2025-01-01", end="2025-01-05") | {"status": "replay"}
    first = bundle(start="2025-01-01", end="2025-01-03") | {"status": "replay"}
    last = bundle(start="2025-01-03", end="2025-01-05") | {"status": "imported"}
    assert not coverage_needs_attention([sample, last, first])
    assert coverage_needs_attention([sample, first])
    gap = last | {"window_start": "2025-01-04T00:00:00Z"}
    assert coverage_needs_attention([sample, first, gap])
    assert coverage_needs_attention([first | {"status": "review"}])


def test_conflicted_window_stays_actionable_on_replay(tmp_path):
    with closing(open_database(tmp_path / "app.sqlite3", schema=APPLICATION_SCHEMA)) as db:
        repo = ApplicationRepository(db)
        original = RecruitmentWindow.model_validate(bundle([event("abcdef01", "acknowledged")]))
        import_window(repo, original)
        changed = RecruitmentWindow.model_validate(bundle([event("abcdef01", "rejected")]))
        assert import_window(repo, changed)["status"] == "review"
        assert import_window(repo, changed)["status"] == "review"
