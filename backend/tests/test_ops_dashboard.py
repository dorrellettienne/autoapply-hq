import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services.ops_dashboard import HEADERS, render, tracker_rows
from hiringcafe_autoapply.services.tracker_sync import normalise, validated
from hiringcafe_autoapply.storage.application_repository import QueueError


def test_status_projection_is_literal_and_html_escapes_untrusted_text():
    row = {
        "id": 42,
        "employer": "<script>alert(1)</script>",
        "title": "=1+1",
        "score": 78,
        "availability": "open",
        "history_status": "unknown",
        "materials_version": None,
        "quality": "not_assessed",
        "status": "Needs review",
        "group": "attention",
        "issues": ["submission_history_unknown"],
        "questions": [],
        "cv_url": None,
        "url": "https://example.com/jobs/42",
    }
    data = {
        "applications": [row],
        "generated_at": "stamp",
        "counts": {"attention": 1},
        "history_counts": {"unknown": 1},
        "confirmed_outcomes": {},
        "ambiguous_outcomes": 0,
        "health": "healthy",
        "last_cycle": "stamp",
    }
    plan = tracker_rows(data)
    assert plan["rows"][0] == HEADERS
    assert plan["rows"][1][2] == "=1+1"
    assert validated(plan) == plan["rows"]
    page = render(data)
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "no submission controls" in page
    assert "https://example.com/jobs/42" in page


def test_tracker_refuses_altered_or_duplicate_rows():
    rows = [HEADERS, [1] + [""] * 10]
    assert normalise([HEADERS, [1], []]) == rows
    assert validated({"rows": rows, "fingerprint": fingerprint(rows)}) == rows
    with pytest.raises(QueueError):
        validated({"rows": rows, "fingerprint": "bad"})
    duplicated = rows + [rows[1]]
    with pytest.raises(QueueError):
        validated({"rows": duplicated, "fingerprint": fingerprint(duplicated)})


@pytest.mark.parametrize(
    "overall", ["conflicting_records", "probable_previous_application", "manual_review_required"]
)
def test_ambiguous_employer_response_is_not_exported_as_confirmed(overall):
    from hiringcafe_autoapply.services.ops_dashboard import confirmed_response_outcomes

    assert (
        confirmed_response_outcomes(
            {
                "outcome": overall,
                "evidence": [{"status": "interview", "confidence": "exact"}],
            }
        )
        == []
    )


def test_only_exact_uncontested_responses_change_tracker_history():
    from hiringcafe_autoapply.services.ops_dashboard import confirmed_response_outcomes

    assert confirmed_response_outcomes(
        {
            "outcome": "confirmed_previous_application",
            "evidence": [
                {"status": "interview", "confidence": "exact"},
                {"status": "interview", "confidence": "exact"},
                {"status": "rejected", "confidence": "probable"},
                {"status": "withdrawn", "confidence": "exact", "conflict": True},
            ],
        }
    ) == ["interview"]
