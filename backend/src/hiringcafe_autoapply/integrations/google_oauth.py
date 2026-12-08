"""Shared desktop OAuth for separately scoped Google clients."""

import logging
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from webbrowser import Error as BrowserError

from .hiringcafe import ProviderError


@contextmanager
def google_session(
    client_file: Path,
    token_file: Path,
    scope: str,
    *,
    authorize: bool,
    authorize_command: str,
    authorization_options: dict[str, str] | None = None,
):
    try:
        from google.auth.transport.requests import AuthorizedSession, Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
        from oauthlib.oauth2 import OAuth2Error
        from requests import Session
        from requests.exceptions import RequestException
    except ImportError as exc:
        raise ProviderError("Install the project with the google extra for Google access") from exc

    for name in ("google.auth", "google_auth_oauthlib", "oauthlib", "requests_oauthlib", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)

    client_file = client_file.resolve()
    token_file = token_file.resolve()
    scopes = [scope]
    try:
        if authorize:
            if client_file == token_file:
                raise ProviderError(
                    "The Google OAuth client and token files must use different paths"
                )

            class TimedFlow(InstalledAppFlow):
                def fetch_token(self, **kwargs):
                    return super().fetch_token(timeout=15, **kwargs)

            try:
                flow = TimedFlow.from_client_secrets_file(client_file, scopes)
            except FileNotFoundError as exc:
                raise ProviderError(
                    f"Google Desktop OAuth client JSON is missing: {client_file}. "
                    "Check the filename or set HIRINGCAFE_GOOGLE_CLIENT_FILE."
                ) from exc
            credentials = flow.run_local_server(
                host="127.0.0.1",
                port=0,
                timeout_seconds=120,
                authorization_prompt_message=None,
                prompt="consent",
                success_message="Authorisation complete. You can close this window.",
                **(authorization_options or {}),
            )
            if set(credentials.granted_scopes or credentials.scopes or []) != {scope}:
                raise ProviderError("Google granted scopes other than the required read-only scope")
            try:
                token_file.parent.mkdir(parents=True, exist_ok=True)
                token_file.write_text(credentials.to_json(), encoding="utf-8")
            except OSError as exc:
                raise ProviderError(f"Could not save Google OAuth token: {token_file}") from exc
        else:
            try:
                credentials = Credentials.from_authorized_user_file(token_file)
            except FileNotFoundError as exc:
                raise ProviderError(
                    f"Generated Google OAuth token is missing: {token_file}. "
                    f"Run {authorize_command} to create it."
                ) from exc
            if set(credentials.scopes or []) != {scope}:
                raise ProviderError(
                    f"Saved Google OAuth token does not have the required read-only scope; "
                    f"run {authorize_command}"
                )
    except WSGITimeoutError as exc:
        raise ProviderError("Timed out waiting for Google OAuth consent") from exc
    except (OAuth2Error, OSError, RequestException, ValueError, BrowserError) as exc:
        raise ProviderError(
            "Google desktop OAuth failed; check the client file and consent"
        ) from exc

    with Session() as refresh_session:
        auth_request = partial(Request(refresh_session), timeout=15)
        with AuthorizedSession(
            credentials, auth_request=auth_request, max_refresh_attempts=0
        ) as session:
            yield session
