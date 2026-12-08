from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.vacancy_content import description_has_role_content
from hiringcafe_autoapply.services.worker_suitability import assessment_context
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        ".",
        ". Key Responsibilities .",
        "Job Description Requirements Benefits",
        "Access denied",
        "Enable Javascript to view this job",
        "Just a moment",
    ],
)
def test_placeholder_descriptions_never_reach_ai_assessment(text):
    assert not description_has_role_content(text)
    request = SimpleNamespace(
        kind="suitability",
        payload={"vacancy": {"description": text, "hiringcafe_url": "https://example.test/job"}},
    )
    with pytest.raises(QueueError, match="Full vacancy description"):
        assessment_context(None, None, request, None, datetime.now(UTC))


def test_actual_role_content_is_preserved():
    assert description_has_role_content(
        "Key Responsibilities: Investigate customer software issues, explain solutions "
        "and document fixes. Requirements: Python, SQL and clear communication."
    )
