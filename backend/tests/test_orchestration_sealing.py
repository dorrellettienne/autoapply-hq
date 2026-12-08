from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest, OrchestrationResponse

SCRIPT = Path(__file__).parents[1] / "scripts" / "seal_orchestration.py"


def test_standalone_hosted_hasher_matches_current_local_contract():
    methods = run_path(str(SCRIPT))
    issued = datetime.now(UTC) - timedelta(seconds=1)
    body = {
        "version": 1,
        "kind": "screening",
        "application_id": 42,
        "hiringcafe_id": "fixture-id",
        "payload": {"questions": [{"id": "q1", "prompt": "Explain café testing 🧪"}]},
    }
    digest = fingerprint(body)
    request = OrchestrationRequest(
        **body, request_id=digest, request_fingerprint=digest, created_at=issued
    ).model_dump(mode="json")
    assert methods["verify_request"](request) == digest
    with pytest.raises(ValueError, match="fingerprint"):
        methods["verify_request"](request | {"application_id": 43})
    sealed = methods["seal_response"](
        request,
        {"status": "completed", "payload": {"suggestions": {"q1": "Tested café inputs."}}},
    )
    assert OrchestrationResponse.model_validate(sealed).response_id == sealed["response_id"]
