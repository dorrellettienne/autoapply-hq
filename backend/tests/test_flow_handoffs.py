"""Regression checks for candidate-vs-system handoff ownership."""

from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.hq_read import review_blocker_label


@pytest.mark.parametrize(
    "category",
    ["cv", "first_name", "last_name", "full_name", "email", "phone", "linkedin", "github"],
)
def test_preparation_owned_fields_are_not_presented_as_unanswered_questions(category):
    app = SimpleNamespace(materials_version=None)
    review = {"snapshot": {"fields": [{"id": "field", "category": category}]}}
    assert (
        review_blocker_label("required_field_unresolved:field", app, review)
        == "prepared_cv_fields_pending"
    )
    # Once materials exist, missing fields must still block real approval.
    app.materials_version = 1
    assert (
        review_blocker_label("required_field_unresolved:field", app, review)
        == "required_field_unresolved"
    )


def test_candidate_question_and_unknown_fields_keep_their_guard():
    app = SimpleNamespace(materials_version=None)
    review = {"snapshot": {"fields": [{"id": "field", "category": "question"}]}}
    assert (
        review_blocker_label("required_field_unresolved:field", app, review)
        == "required_field_unresolved"
    )
    assert (
        review_blocker_label("required_field_unresolved:unknown", app, review)
        == "required_field_unresolved"
    )
    assert (
        review_blocker_label("application_fields_unverified", app, review)
        == "application_fields_unverified"
    )


def test_recovered_capture_grant_spans_hourly_review_but_is_never_renewed(tmp_path):
    from hiringcafe_autoapply.models.application import fingerprint
    from hiringcafe_autoapply.services.bridge import (
        ACTIVE_PROCESSING_MINUTES,
        DURABLE_CV_PROCESSING_MINUTES,
        initial_processing_minutes,
    )
    from hiringcafe_autoapply.services.cv_recovery import journal_path
    from hiringcafe_autoapply.services.orchestration import safe_write

    settings = SimpleNamespace(orchestration_directory=tmp_path)
    prior = "a" * 64
    successor = "b" * 64
    request = SimpleNamespace(kind="preparation", request_id="c" * 64, payload={})
    dispatch = {
        "id": successor,
        "version": 2,
        "worker": "hosted-chatgpt",
        "fence": 2,
        "claim_nonce": None,
        "policy_id": 10,
    }
    permit = {"dispatch_id": prior, "request_id": request.request_id, "policy_id": 10}
    safe_write(
        journal_path(settings, prior),
        {
            "status": "fence_reserved",
            "successor": successor,
            "verified": {
                "status": "capture_verified_review_missing",
                "permit": permit,
                "permit_fingerprint": fingerprint(permit),
            },
        },
    )
    assert initial_processing_minutes(settings, request, dispatch) == DURABLE_CV_PROCESSING_MINUTES
    dispatch["claim_nonce"] = "d" * 64
    assert initial_processing_minutes(settings, request, dispatch) == ACTIVE_PROCESSING_MINUTES
    dispatch["claim_nonce"] = None
    dispatch["policy_id"] = 11
    assert initial_processing_minutes(settings, request, dispatch) == ACTIVE_PROCESSING_MINUTES
