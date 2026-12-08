"""A required attachment traverses the real writing, review and manual handoff seams."""

import base64
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_orchestration import run_synthetic_preparation_chain

from hiringcafe_autoapply.models.candidate import CandidateBundle
from hiringcafe_autoapply.models.orchestration import OrchestrationResponse
from hiringcafe_autoapply.services import hq_read, local_hq
from hiringcafe_autoapply.services.application_browser import latest_observation, save_observation
from hiringcafe_autoapply.services.application_history import export_tracker_update
from hiringcafe_autoapply.services.application_submission import (
    Confirmation,
    approve,
    finish,
    preflight,
    reserve,
)
from hiringcafe_autoapply.services.bridge import PreparationPolicy, set_policy
from hiringcafe_autoapply.services.orchestration import (
    import_response,
    read_json,
    review_application,
)
from hiringcafe_autoapply.storage.application_repository import QueueError
from hiringcafe_autoapply.storage.candidate_repository import (
    CandidateRepository,
    open_candidate_database,
)
from scripts.seal_orchestration import seal_response


def test_required_letter_from_detection_through_approved_manual_outcome(tmp_path, monkeypatch):
    settings = run_synthetic_preparation_chain(monkeypatch, tmp_path, False)
    settings.bridge_folder_id = "folder"
    for name in (
        "database_path",
        "candidate_database_path",
        "application_database_path",
        "orchestration_directory",
        "bridge_folder_id",
        "google_cv_document_id",
    ):
        monkeypatch.setenv("HIRINGCAFE_" + name.upper(), str(getattr(settings, name)))
    with closing(open_candidate_database(settings.candidate_database_path)) as db:
        CandidateRepository(db).import_records(
            CandidateBundle.model_validate(
                {
                    "version": 1,
                    "records": [
                        {
                            "id": "cert",
                            "kind": "certification",
                            "name": "Synthetic certification",
                            "verification": "self_reported",
                            "source": {"kind": "candidate"},
                            "updated_at": datetime.now(UTC).isoformat(),
                        }
                    ],
                }
            ).records
        )
    with local_hq.writable_queue(settings) as queue:
        set_policy(
            queue.repo,
            PreparationPolicy(
                expires_at=datetime.now(UTC) + timedelta(hours=2),
                application_ids=[1],
                evidence_ids=["profile", "cert"],
                master_document_id=settings.google_cv_document_id,
                private_folder_id="folder",
                approval_reference="Synthetic cover-letter flow",
            ),
        )
        old = latest_observation(queue.repo, 1)
        raw = {
            k: v
            for k, v in old.items()
            if k not in {"fingerprint", "first_observed_at", "observed_at"}
        }
        raw["fields"].append(
            {
                "id": "browser-44444444444444444444",
                "label": "Cover Letter",
                "type": "file",
                "category": "cover_letter",
                "requirement": "required",
                "candidate_input": True,
                "accept": ".pdf",
            }
        )
        save_observation(queue.repo, 1, raw)
        queue.now = datetime.now(UTC)
        before = preflight(queue, 1, manual=True)
        assert "required_field_unresolved:browser-44444444444444444444" in before["blockers"]
        outcome, created, _ = review_application(
            settings,
            queue,
            settings.orchestration_directory,
            queue.repo.get(1),
            allow_browser=False,
            refresh_quality=False,
            evidence=[],
            source_checks_ok=True,
        )
        assert created == 1, outcome
        [request] = [
            read_json(p)
            for p in (settings.orchestration_directory / "outbox").glob("*.json")
            if read_json(p)["kind"] == "screening"
        ]
        [question] = request["payload"]["questions"]
        assert question["id"] == "browser-44444444444444444444"
        quality = {
            "scores": {
                "relevance": 25,
                "voice": 22,
                "evidence": 20,
                "originality": 18,
                "clarity": 10,
            },
            "unsupported_claims": False,
            "private_disclosures": False,
            "write_like_me_invoked": True,
            "style_source_reference": "synthetic external style service",
            "revision_attempts": 0,
            "review_mode": "structured_self_review",
            "self_review_reference": "synthetic AI boundary",
            "question_evidence": {question["id"]: ["cert"]},
        }
        # Only the actual external AI reply is synthetic; production validates and imports it.
        response = OrchestrationResponse.model_validate(
            seal_response(
                request,
                {
                    "status": "completed",
                    "payload": {
                        "suggestions": {
                            question["id"]: (
                                "Dear hiring team,\n\nI hold the synthetic certification."
                                "\n\nKind regards,\nSynthetic Candidate"
                            )
                        },
                        "unsupported_question_ids": [],
                        "quality_review": quality,
                    },
                },
            )
        )
        assert (
            import_response(settings, queue, settings.orchestration_directory, response)
            == "completed"
        )
        assert "additional_attachments_require_manual_submission" in preflight(queue, 1)["blockers"]
        ready = preflight(queue, 1, manual=True)
        assert ready["blockers"] == []
        letter = next(f for f in ready["snapshot"]["fields"] if f["category"] == "cover_letter")
        pdf = Path(letter["value"])
        original = pdf.read_bytes()
        assert original.startswith(b"%PDF-")
        app = queue.repo.get(1)
        assert app.materials_version == 1
        projected = hq_read.projection(settings, sample_ids={1})["applications"][0]
        assert projected["review_ready"] and projected["review_snapshot"]["manual"]
        displayed = next(f for f in projected["fields"] if f["category"] == "cover_letter")
        assert base64.b64decode(displayed["draft_pdf_base64"]) == original
        approve(
            queue, 1, ready["fingerprint"], "Synthetic reviewed CV and cover letter", manual=True
        )
        assert preflight(queue, 1, manual=True)["approval_current"]
        approved = hq_read.projection(settings, sample_ids={1})["applications"][0]
        approved_letter = next(f for f in approved["fields"] if f["category"] == "cover_letter")
        assert base64.b64decode(approved_letter["draft_pdf_base64"]) == original
        # Altered bytes cannot silently reuse approval or reach execution.
        pdf.write_bytes(original + b"changed")
        with pytest.raises(QueueError, match="bytes changed"):
            preflight(queue, 1, manual=True)
        pdf.write_bytes(original)
        attempt, _ = reserve(queue, 1, ready["fingerprint"], manual=True)
        during = hq_read.projection(settings, sample_ids={1})["applications"][0]
        letter = next(f for f in during["fields"] if f["category"] == "cover_letter")
        assert base64.b64decode(letter["draft_pdf_base64"]) == original
        assert letter["draft_text"] == displayed["draft_text"]
        pdf.write_bytes(original + b"changed")
        changed = hq_read.projection(settings, sample_ids={1})["applications"][0]
        assert not changed["fields"]
        assert "review_data_unavailable" in changed["blockers"]
        pdf.write_bytes(original)
        finish(
            queue,
            1,
            attempt,
            Confirmation(
                kind="synthetic_confirmation",
                reference="SYN-COVER-001",
                observed_at=datetime.now(UTC),
            ),
        )
        assert export_tracker_update(queue, queue.repo.get(1)).status == "submitted"
        after = hq_read.projection(settings, sample_ids={1})["applications"][0]
        assert base64.b64decode(after["fields"][0]["draft_pdf_base64"]) == original
