from datetime import UTC, datetime

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest, OrchestrationResponse
from hiringcafe_autoapply.services.worker_suitability import seal
from hiringcafe_autoapply.storage.application_repository import QueueError


def fixture():
    vacancy = {
        "description": "Support engineering",
        "hiringcafe_url": "https://hiringcafe.com/job/example",
    }
    body = {
        "version": 1,
        "kind": "suitability",
        "application_id": 1,
        "hiringcafe_id": "example",
        "payload": {"vacancy": vacancy, "vacancy_fingerprint": fingerprint(vacancy)},
    }
    req = OrchestrationRequest(
        **body,
        request_id=fingerprint(body),
        request_fingerprint=fingerprint(body),
        created_at=datetime.now(UTC),
    )
    context = {"vacancy_fingerprint": fingerprint(vacancy), "context_fingerprint": "bound"}
    draft = {
        "context_fingerprint": "bound",
        "score": 74,
        "skills_gaps": ["No professional IT support experience"],
    }
    return req, context, draft


def test_actual_judgement_seals_as_ordinary_response():
    req, context, draft = fixture()
    result = OrchestrationResponse.model_validate(seal(req, context, draft, datetime.now(UTC)))
    assert result.payload["score"] == 74
    assert result.payload["vacancy_fingerprint"] == context["vacancy_fingerprint"]


def test_context_change_and_extra_fields_refused():
    req, context, draft = fixture()
    for invalid in (draft | {"context_fingerprint": "other"}, draft | {"invented": True}):
        with pytest.raises(QueueError):
            seal(req, context, invalid, datetime.now(UTC))


def test_no_default_score_and_type_validation():
    req, context, draft = fixture()
    with pytest.raises(QueueError):
        seal(req, context, {k: v for k, v in draft.items() if k != "score"}, datetime.now(UTC))
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        seal(req, context, draft | {"score": 101}, datetime.now(UTC))
