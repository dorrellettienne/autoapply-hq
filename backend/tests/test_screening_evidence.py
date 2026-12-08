from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import State
from hiringcafe_autoapply.models.orchestration import ScreeningResponse
from hiringcafe_autoapply.services.screening_evidence import (
    evidence_projection,
    question_partition,
    screening_context,
    validate_screening_result,
)
from hiringcafe_autoapply.storage.application_repository import QueueError

QUESTIONS = [
    {"id": "summary", "prompt": "* Summary", "required": True},
    {"id": "address", "prompt": "* Address", "required": True},
    {"id": "postcode", "prompt": "Postcode", "required": False},
    {"id": "test", "prompt": "Explain how TCP works", "required": True},
    {"id": "visa", "prompt": "Describe your visa status", "required": True},
]


def test_required_cover_attachment_enters_existing_evidence_bound_writing_queue():
    from hiringcafe_autoapply.services.application_browser import screening_questions

    observation = {"fields": [
        {"id": "letter", "label": "Cover Letter", "category": "cover_letter",
         "type": "file", "requirement": "required"},
        {"id": "optional", "label": "Cover Letter", "category": "cover_letter",
         "type": "file", "requirement": "optional"},
        {"id": "cv", "label": "CV", "category": "cv",
         "type": "file", "requirement": "required"},
    ]}
    questions = screening_questions(observation)
    assert questions == [{"id": "letter", "prompt": "Cover Letter", "required": True}]
    assert question_partition(questions) == (["letter"], [])


def candidates():
    entries = {
        "p": {"kind": "profile", "email": "private@example.invalid", "phone": "1234"},
        "c": {"kind": "certification", "name": "Example cert", "credential_id": "secret"},
        "r": {"kind": "responsibility", "parent_id": "not-selected", "statement": "Wrote tests"},
        "e": {"kind": "eligibility", "requires_sponsorship": True},
    }
    return SimpleNamespace(
        evidence=lambda ids: [
            {
                "id": i,
                "verification": "self_reported",
                "record": entries[i] | {"source": {"locator": "private-location"}},
            }
            for i in ids
        ]
    )


def test_minimise_evidence_and_candidate_only_fields():
    assert question_partition(QUESTIONS) == (["summary"], ["address", "postcode", "test", "visa"])
    assert evidence_projection(candidates(), ["p", "c", "r", "e"]) == [
        {
            "id": "c",
            "verification": "self_reported",
            "kind": "certification",
            "facts": {"name": "Example cert"},
        },
        {
            "id": "r",
            "verification": "self_reported",
            "kind": "responsibility",
            "facts": {"statement": "Wrote tests"},
        },
    ]


def test_scope_current_policy_and_protection(monkeypatch):
    now = datetime.now(UTC)
    policy = {
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "application_ids": [87],
        "evidence_ids": ["p", "r"],
        "master_document_id": "master",
        "private_folder_id": "folder",
        "approval_reference": "test",
    }
    import json

    db = SimpleNamespace(
        execute=lambda sql, *args: (
            []
            if "application_events" in sql
            else SimpleNamespace(fetchone=lambda: (9, json.dumps(policy)))
        )
    )
    app = SimpleNamespace(id=87, state=State.QUEUED, history_status="clear")
    job = SimpleNamespace(employer="Example", description="Test engineer")
    view = {"vacancy": job, "issues": [], "employer_availability": True}
    queue = SimpleNamespace(
        repo=SimpleNamespace(db=db), view=lambda _: view, candidates=candidates()
    )
    settings = SimpleNamespace(google_cv_document_id="master", bridge_folder_id="folder")
    result = screening_context(queue, settings, app, QUESTIONS, now)
    assert result["screening_policy_id"] == 9
    assert [x["id"] for x in result["evidence"]] == ["r"]
    with pytest.raises(QueueError, match="policy_blocked"):
        screening_context(queue, settings, app, QUESTIONS, now + timedelta(hours=2))
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.hq.protected",
        lambda employer: employer == "Example excluded employer",
    )
    job.employer = "Example excluded employer"
    with pytest.raises(QueueError, match="eligibility_unverified"):
        screening_context(queue, settings, app, QUESTIONS, now)
    job.employer = "Example"
    with pytest.raises(QueueError, match="candidate_input_only"):
        screening_context(queue, settings, app, QUESTIONS[1:], now)


def test_drafts_require_mapping_review_and_manual_fields_unresolved():
    context = {
        "draft_question_ids": ["summary"],
        "candidate_only_question_ids": ["address"],
        "evidence": [{"id": "r"}],
        "writing_quality_version": 2,
    }
    quality = {
        "scores": {"relevance": 25, "voice": 22, "evidence": 20, "originality": 18, "clarity": 10},
        "unsupported_claims": False,
        "private_disclosures": False,
        "write_like_me_invoked": True,
        "style_source_reference": "fixture",
        "revision_attempts": 0,
        "review_mode": "structured_self_review",
        "self_review_reference": "fixture-review",
        "question_evidence": {"summary": ["r"]},
    }
    valid = ScreeningResponse(
        suggestions={"summary": "I wrote tests."},
        unsupported_question_ids=["address"],
        quality_review=quality,
    )
    validate_screening_result(context, valid)
    with pytest.raises(QueueError, match="candidate-only"):
        validate_screening_result(
            context,
            valid.model_copy(
                update={"suggestions": {"address": "guessed", "summary": "I wrote tests."}}
            ),
        )
    with pytest.raises(QueueError, match="unauthorised evidence"):
        validate_screening_result(
            context,
            valid.model_copy(
                update={"quality_review": quality | {"question_evidence": {"summary": ["outside"]}}}
            ),
        )
    with pytest.raises(QueueError, match="quality"):
        validate_screening_result(
            context,
            valid.model_copy(update={"quality_review": quality | {"write_like_me_invoked": False}}),
        )
