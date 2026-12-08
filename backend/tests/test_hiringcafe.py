from pathlib import Path

import pytest

from hiringcafe_autoapply.integrations.hiringcafe import (
    JsonHiringCafeProvider,
    ProviderError,
    TransientProviderError,
    request,
)

FIXTURE = Path(__file__).parent / "fixtures" / "hiringcafe_jobs.json"


def test_fixture_provider():
    provider = JsonHiringCafeProvider(FIXTURE)
    assert len(provider.saved_searches(timeout=1)) == 1
    first = provider.page("public", "software/london-hybrid", None, timeout=1)
    second = provider.page("public", first.query, first.next_cursor, timeout=1)
    assert second.complete
    assert provider.detail("synthetic-backend", timeout=1)["description"]


def test_invalid_bundle(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"platform":"another-site","version":1,"pages":[]}', encoding="utf-8")
    with pytest.raises(ProviderError, match="valid HiringCafe"):
        JsonHiringCafeProvider(path)


def test_connection_failure_is_bounded():
    timeouts = []
    waits = []

    def unavailable(timeout):
        timeouts.append(timeout)
        raise ConnectionError()

    with pytest.raises(ProviderError, match="unavailable"):
        request(unavailable, wait=waits.append)
    assert timeouts == [15, 15, 15]
    assert waits == [1, 2]


def test_rate_limited_request_honours_delay_and_recovers():
    waits = []
    outcomes = iter([TransientProviderError(retry_after=5), "ok"])

    def operation(timeout):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    assert request(operation, wait=waits.append) == "ok"
    assert waits == [5]


def test_long_rate_limit_stops_without_retry():
    def operation(timeout):
        raise TransientProviderError(retry_after=120)

    with pytest.raises(ProviderError, match="rate limited"):
        request(operation, wait=lambda _: pytest.fail("should return control"))
