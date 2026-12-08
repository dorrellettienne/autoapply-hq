import pytest

from hiringcafe_autoapply.services.orchestration import validate_writing_review
from hiringcafe_autoapply.storage.application_repository import QueueError


def review():
    return {
        "scores": {"relevance": 22, "voice": 22, "evidence": 18, "originality": 16, "clarity": 8},
        "unsupported_claims": False,
        "private_disclosures": False,
        "write_like_me_invoked": True,
        "style_source_reference": "style invocation",
        "revision_attempts": 2,
    }


@pytest.mark.parametrize(
    "mode,reference",
    [
        ("independent", "independent_reviewer_reference"),
        ("structured_self_review", "self_review_reference"),
    ],
)
def test_valid_review_modes(mode, reference):
    validate_writing_review(review() | {"review_mode": mode, reference: "review provenance"}, 2)


@pytest.mark.parametrize(
    "change",
    [
        {"unsupported_claims": True},
        {"private_disclosures": True},
        {"write_like_me_invoked": False},
        {"revision_attempts": 3},
        {"scores": {"relevance": 1, "voice": 1, "evidence": 1, "originality": 1, "clarity": 1}},
        {"self_review_reference": ""},
        {"independent_reviewer_reference": "misleading independent reviewer"},
        {"review_mode": "unknown"},
    ],
)
def test_invalid_review_is_blocked(change):
    with pytest.raises(QueueError):
        validate_writing_review(
            review()
            | {
                "review_mode": "structured_self_review",
                "self_review_reference": "separate evaluation pass",
            }
            | change,
            2,
        )


def test_legacy_review_still_requires_independent_provenance():
    with pytest.raises(QueueError):
        validate_writing_review(
            review() | {"review_mode": "structured_self_review", "self_review_reference": "pass"}, 1
        )
