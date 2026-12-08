"""Cross-workstream scenario with synthetic identities and real queue contracts."""

from datetime import UTC, datetime

import pytest
from test_application_queue import workspace  # noqa: F401

from hiringcafe_autoapply.models.handoff import HandoffBundle, SyncReport
from hiringcafe_autoapply.services.application_history import effective_history
from hiringcafe_autoapply.services.discovery_publish import prepare
from hiringcafe_autoapply.services.hq_workflow import workflow_for
from hiringcafe_autoapply.services.intelligence_route import route
from hiringcafe_autoapply.services.private_preparation import eligibility_reason
from hiringcafe_autoapply.services.sync import queue_bundle, reconcile
from hiringcafe_autoapply.storage.application_repository import QueueError


def test_discovery_to_history_gate_to_dashboard_without_live_services(workspace):  # noqa: F811
    queue, repo, _ = workspace
    stamp = datetime(2026, 11, 28, 12, tzinfo=UTC)
    assert route(stamp.isoformat())["branch"] == "discovery"
    sample = {
        "run_id": "cross-workstream-fixture",
        "run_timestamp": stamp.isoformat(),
        "searches": [
            {
                "discovery_source": "public",
                "query": "qa/london-hybrid",
                "status": "partial",
                "matches": 1,
            }
        ],
        "observations": [
            {
                "discovery_source": "public",
                "query": "qa/london-hybrid",
                "job": {
                    "hiringcafe_id": "cross-fixture",
                    "employer": "Synthetic Labs",
                    "title": "QA Engineer",
                    "description": "Python test automation",
                    "suitability_score": 78,
                    "skills_gaps": ["Commercial experience"],
                    "availability": "open",
                },
            }
        ],
    }
    bundle, plan = prepare(sample)
    parsed = queue_bundle([plan["headers"], *plan["rows"]], SyncReport(source="google_sheets"))
    assert parsed == HandoffBundle.model_validate(bundle)
    for _ in range(2):
        assert reconcile(repo, "json", lambda _: parsed).invalid_rows == 0
    (app,) = queue.add(["cross-fixture"])
    view = queue.view(app)
    assert view["effective_score"] == 78
    assert len(queue.repo.list_applications()) == 1
    assert effective_history(queue.repo, app, view["vacancy"])["outcome"] == "history_unavailable"
    assert app.history_status == "unknown"
    assert eligibility_reason(view, {app.id}, set(), None) == "eligibility_unverified"
    assert (
        workflow_for({"state": "queued", "issues": view["issues"]}, None, None, True)["group"]
        == "attention"
    )
    # This is a synthetic candidate confirmation, never an inference from missing email.
    queue.reconcile(app.id, "clear", "Synthetic candidate confirmed exact fixture")
    cleared = queue.view(queue.repo.get(app.id))
    assert cleared["application"].history_status == "clear"
    assert eligibility_reason(cleared, {app.id}, set(), None) is None
    # An unverified form no longer prevents private preparation. It must still
    # prevent approval/submission, even after history is confirmed.
    from hiringcafe_autoapply.services.application_submission import preflight

    assert "employer_open_form_unverified" in preflight(queue, app.id)["blockers"]
    assert cleared["application"].materials_version is None
    assert cleared["application"].approved_version is None
    with pytest.raises(QueueError):
        queue.preparation_request(app.id, ["not-authorised"], ["cv"], [])
