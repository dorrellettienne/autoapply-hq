from unittest.mock import Mock

import pytest

from hiringcafe_autoapply.config import Settings
from hiringcafe_autoapply.integrations.google_sheets import READONLY_SCOPE, fetch_values, read_queue
from hiringcafe_autoapply.integrations.hiringcafe import ProviderError, request

pytest.importorskip("google_auth_oauthlib")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "authorisation failed"),
        (403, "access denied"),
        (404, "spreadsheet unavailable"),
        (400, "verify the HiringCafe Queue tab"),
    ],
)
def test_http_access_failures_are_safe_and_not_retried(status, message):
    session = Mock()
    session.get.return_value.status_code = status
    session.get.return_value.json.return_value = {"error": {"errors": []}}
    with pytest.raises(ProviderError, match=message):
        request(lambda timeout: fetch_values(session, "https://example.invalid", timeout=timeout))
    assert session.get.call_count == 1


def test_network_failure_retries_and_bounds_timeout():
    from requests.exceptions import Timeout

    session = Mock()
    session.get.side_effect = Timeout("Sensitive transport detail")
    waits = []
    with pytest.raises(ProviderError, match="Provider unavailable"):
        request(
            lambda timeout: fetch_values(session, "https://example.invalid", timeout=timeout),
            wait=waits.append,
        )
    assert waits == [1, 2]
    assert all(call.kwargs["timeout"] == 15 for call in session.get.call_args_list)
    assert session.get.call_count == 3


@pytest.mark.parametrize("status", [429, 403])
def test_google_rate_limit_uses_retry_after(status):
    rate_limited = Mock(status_code=status, headers={"Retry-After": "7"})
    rate_limited.json.return_value = {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}
    ok = Mock(status_code=200)
    ok.json.return_value = {"values": [["valid"]]}
    session = Mock()
    session.get.side_effect = [rate_limited, ok]
    waits = []
    values = request(
        lambda timeout: fetch_values(session, "https://example.invalid", timeout=timeout),
        wait=waits.append,
    )
    assert values == [["valid"]]
    assert waits == [7]


def test_read_queue_uses_read_only_token_and_only_gets_queue_header(monkeypatch, tmp_path):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials

    path = tmp_path / "synthetic-token.json"
    path.write_text(
        Credentials(
            "synthetic-token",
            refresh_token="synthetic-refresh",
            client_id="synthetic-client",
            client_secret="synthetic-secret",
            token_uri="https://oauth2.googleapis.com/token",
            scopes=[READONLY_SCOPE],
        ).to_json(),
        encoding="utf-8",
    )
    response = Mock(status_code=200)
    response.json.return_value = {"values": [["example"]]}
    get = Mock(return_value=response)
    monkeypatch.setattr(AuthorizedSession, "get", get)
    result = read_queue(
        Settings(
            google_spreadsheet_id="synthetic-sheet",
            google_token_file=path,
        ),
        header_only=True,
    )
    assert result == [["example"]]
    get.assert_called_once_with(
        "https://sheets.googleapis.com/v4/spreadsheets/synthetic-sheet/"
        "values/%27HiringCafe%20Queue%27%21A1%3AI1",
        params={"valueRenderOption": "UNFORMATTED_VALUE"},
        timeout=15,
        allow_redirects=False,
    )


@pytest.mark.parametrize(
    ("authorize", "filename", "message"),
    [
        (True, "client.json", "Google Desktop OAuth client JSON is missing"),
        (False, "token.json", "Generated Google OAuth token is missing"),
    ],
)
def test_missing_oauth_file_reports_its_absolute_path(
    monkeypatch, tmp_path, authorize, filename, message
):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ProviderError, match=message) as error:
        read_queue(
            Settings(
                google_spreadsheet_id="synthetic-sheet",
                google_client_file="client.json",
                google_token_file="token.json",
            ),
            authorize=authorize,
        )
    assert str(tmp_path / filename) in str(error.value)


def test_authorize_creates_token_without_reading_one(monkeypatch, tmp_path):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    client = tmp_path / "client.json"
    token = tmp_path / "token.json"
    flow = Mock()
    flow.run_local_server.return_value = Mock(
        granted_scopes=[READONLY_SCOPE], to_json=Mock(return_value="{}")
    )
    open_client = Mock(return_value=flow)
    monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file", open_client)
    load_token = Mock(side_effect=AssertionError("Authorisation must not load a saved token"))
    monkeypatch.setattr(Credentials, "from_authorized_user_file", load_token)
    response = Mock(status_code=200)
    response.json.return_value = {"values": [["header"]]}
    monkeypatch.setattr(AuthorizedSession, "get", Mock(return_value=response))

    assert not token.exists()
    assert read_queue(
        Settings(
            google_spreadsheet_id="synthetic-sheet",
            google_client_file=client,
            google_token_file=token,
        ),
        authorize=True,
    ) == [["header"]]
    open_client.assert_called_once_with(client.resolve(), [READONLY_SCOPE])
    flow.run_local_server.assert_called_once()
    load_token.assert_not_called()
    assert token.is_file()
