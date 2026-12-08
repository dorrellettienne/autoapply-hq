import pytest
from test_application_queue import job, publish, workspace  # noqa: F401

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.services.application_history import effective_history
from hiringcafe_autoapply.services.history_review import apply_decisions, identity, render
from hiringcafe_autoapply.storage.application_repository import QueueError


def row(queue, app, decision="not_applied"):
    view = queue.view(queue.repo.get(app.id))
    app = view["application"]
    binding = identity(app, view["vacancy"], effective_history(queue.repo, app, view["vacancy"]))
    return {
        "application_id": app.id,
        "decision_fingerprint": fingerprint(binding),
        "decision": decision,
    }


def scenario(workspace):  # noqa: F811
    q, repo, _ = workspace
    for key in ("history-a", "history-b", "history-c"):
        publish(repo, job(key, score=80, gaps=[], availability="open"))
    return q, q.add(["history-a", "history-b", "history-c"])


def test_batch_is_preview_only_until_explicit_reference(workspace):  # noqa: F811
    q, apps = scenario(workspace)
    payload = {
        "version": 1,
        "decisions": [
            row(q, apps[0]),
            row(q, apps[1], "already_applied"),
            row(q, apps[2], "unsure"),
        ],
    }
    assert apply_decisions(q, payload)["status"] == "preview_only"
    assert all(q.repo.get(a.id).history_status == "unknown" for a in apps)
    with pytest.raises(QueueError, match="reference"):
        apply_decisions(q, payload, commit=True)
    result = apply_decisions(
        q, payload, commit=True, candidate_reference="Synthetic explicit confirmation"
    )
    assert result["submission_authorised"] is False
    assert [q.repo.get(a.id).history_status for a in apps] == [
        "clear",
        "previously_submitted",
        "unknown",
    ]
    assert all(q.repo.get(a.id).approved_version is None for a in apps)
    replay = apply_decisions(
        q, payload, commit=True, candidate_reference="Synthetic explicit confirmation"
    )
    assert sorted(x["status"] for x in replay["results"]) == [
        "replay",
        "replay",
        "unchanged_unsure",
    ]


def test_stale_or_duplicate_batch_fails_atomically(workspace):  # noqa: F811
    q, apps = scenario(workspace)
    rows = [row(q, apps[0]), row(q, apps[1])]
    with pytest.raises(QueueError, match="duplicate"):
        apply_decisions(
            q,
            {"version": 1, "decisions": [rows[0], rows[0]]},
            commit=True,
            candidate_reference="Synthetic explicit confirmation",
        )
    rows[1]["decision_fingerprint"] = "f" * 64
    with pytest.raises(QueueError, match="context changed"):
        apply_decisions(
            q,
            {"version": 1, "decisions": rows},
            commit=True,
            candidate_reference="Synthetic explicit confirmation",
        )
    assert all(q.repo.get(a.id).history_status == "unknown" for a in apps)


def test_no_implicit_clear_or_approval_in_review_html():
    page = render(
        {
            "items": [
                {
                    "application_id": 1,
                    "employer": "<script>alert(1)</script>",
                    "title": "Engineer",
                    "location": "London",
                    "fit": 80,
                    "url": "https://example.com/job",
                    "decision_fingerprint": "f" * 64,
                    "unlocks_preparation": True,
                    "other_blockers": [],
                }
            ]
        }
    )
    assert "Not sure / leave unchanged" in page and "Nothing is written by this page" in page
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "form-action 'none'" in page
