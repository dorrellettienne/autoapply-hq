from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.integrations.hiringcafe import ProviderError
from hiringcafe_autoapply.integrations.hiringcafe_mcp import ENDPOINT, detail


def job():
    return {
        "id": "abc123",
        "company": "Example",
        "title": "QA Engineer",
        "description": "Full description",
        "applyUrl": "https://hiringcafe.com/job/qa-abc123",
    }


def response(value, status=200):
    return SimpleNamespace(status_code=status, json=lambda: value)


def test_public_mcp_only_sends_public_id():
    def post(url, **kwargs):
        assert url == ENDPOINT
        assert kwargs["json"]["params"] == {
            "name": "get_hiringcafe_job_details",
            "arguments": {"job_id": "abc123"},
        }
        assert kwargs["allow_redirects"] is False
        assert "Authorization" not in kwargs["headers"]
        return response({"id": 1, "result": {"structuredContent": {"job": job()}}})

    assert detail("abc123", post=post) == job()


@pytest.mark.parametrize(
    "updates",
    [
        {"id": "wrong"},
        {"description": ""},
        {"applyUrl": "https://example.com/job/qa-abc123"},
        {"applyUrl": "https://hiringcafe.com/job/qa-wrong"},
    ],
)
def test_mismatch_fails_closed(updates):
    with pytest.raises(ProviderError):
        detail(
            "abc123",
            post=lambda *a, **kw: response(
                {"id": 1, "result": {"structuredContent": {"job": job() | updates}}}
            ),
        )


@pytest.mark.parametrize("status", [301, 401, 429, 500])
def test_no_redirect_or_automatic_retry(status):
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        return response({}, status)

    with pytest.raises(ProviderError):
        detail("abc123", post=post)
    assert len(calls) == 1
