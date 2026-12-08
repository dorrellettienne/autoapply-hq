import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.services.history_plan import history_plan


def test_history_plan_prioritises_unlocking_work_without_clearing(monkeypatch):
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.history_plan.protected",
        lambda employer: employer == "Example excluded employer",
    )
    stamp = datetime.now(UTC)
    policy = {
        "expires_at": (stamp + timedelta(hours=1)).isoformat(),
        "application_ids": [1, 2, 3, 4, 5],
        "evidence_ids": ["project"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "fixture",
    }

    def view(i, employer, score, *, open_=False, status="unknown"):
        app = SimpleNamespace(
            id=i,
            hiringcafe_id=f"id-{i}",
            state=State.QUEUED,
            history_status=status,
            materials_version=None,
        )
        job = SimpleNamespace(
            employer=employer,
            title="Test engineer",
            availability="open" if open_ else "unknown",
            canonical_application_url=None,
            application_url=None,
            hiringcafe_url=None,
            posted_at=None,
            description="Software testing",
        )
        return {
            "application": app,
            "vacancy": job,
            "effective_score": score,
            "issues": ["submission_history_unknown"] + ([] if open_ else ["vacancy_unknown"]),
            "employer_availability": {"fingerprint": "fixture"} if open_ else None,
        }

    rows = [
        view(1, "Closed history gap", 65, open_=True),
        view(2, "Unverified", 99),
        view(3, "Example excluded employer", 100, open_=True),
        view(4, "Previous applicant", 90, open_=True),
        view(5, "Already confirmed", 80, open_=True, status="clear"),
    ]
    db = SimpleNamespace(
        execute=lambda sql: (
            SimpleNamespace(fetchone=lambda: (9, json.dumps(policy)))
            if "bridge_policies" in sql
            else []
        )
    )
    queue = SimpleNamespace(repo=SimpleNamespace(db=db), queue=lambda: rows)
    settings = SimpleNamespace(google_cv_document_id="master", bridge_folder_id="folder")
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.history_plan.effective_history",
        lambda repo, app, job: {
            "outcome": "probable_previous_application" if app.id == 4 else "no_matching_record",
            "fingerprint": str(app.id),
        },
    )
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.history_plan.latest_observation",
        lambda *args: {
            "fingerprint": "fixture",
            "availability": "open",
            "form_accessible": True,
            "authentication": "not_observed",
            "fields": [],
        },
    )
    result = history_plan(queue, settings, limit=1, timestamp=stamp)
    assert result["candidate_confirmation_total"] == 2
    assert result["possible_prior_application_total"] == 1
    assert result["candidate_confirmation"][0]["application_id"] == 1
    assert result["possible_prior_application"][0]["application_id"] == 4
    assert result["history_changed"] is False
    assert rows[0]["application"].history_status == "unknown"
    assert result["candidate_confirmation"][0]["next_action"] == "candidate_confirmation_required"

    assert result["candidate_confirmation"][0]["unlocks_preparation"] is True
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.history_plan.latest_observation", lambda *args: None
    )
    result = history_plan(queue, settings, limit=2, timestamp=stamp)
    assert all(row["unlocks_preparation"] for row in result["candidate_confirmation"])
    assert result["candidate_confirmation"][0]["remaining_preparation_blocker"] is None
