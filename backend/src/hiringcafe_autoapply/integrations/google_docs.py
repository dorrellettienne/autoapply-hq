"""Read Google Docs through a Docs-only OAuth token."""

import re

from ..config import Settings
from .google_oauth import google_session
from .google_sheets import retry_delay
from .hiringcafe import ProviderError, TransientProviderError, request

DOCS_SCOPE = "https://www.googleapis.com/auth/documents.readonly"
AUTHORIZE = "check-google-docs-connection --authorize"


def fetch_document(session, url: str, *, timeout: float) -> dict:
    from google.auth.exceptions import RefreshError, TransportError
    from requests.exceptions import ConnectionError as RequestsConnectionError
    from requests.exceptions import RequestException, Timeout

    try:
        response = session.get(
            url,
            params={
                "includeTabsContent": "true",
                "suggestionsViewMode": "PREVIEW_WITHOUT_SUGGESTIONS",
            },
            timeout=timeout,
            allow_redirects=False,
        )
    except (RequestsConnectionError, Timeout, TransportError) as exc:
        raise TransientProviderError() from exc
    except RefreshError as exc:
        if exc.retryable:
            raise TransientProviderError() from exc
        raise ProviderError(f"Google Docs token refresh failed; run {AUTHORIZE}") from exc
    except RequestException as exc:
        raise ProviderError("Google Docs request failed") from exc
    status = response.status_code
    if status == 429 or 500 <= status < 600:
        raise TransientProviderError(retry_delay(response.headers.get("Retry-After")))
    if status == 401:
        raise ProviderError(f"Google Docs authorisation expired or was revoked; run {AUTHORIZE}")
    if status == 403:
        raise ProviderError(
            "Google Docs access denied; enable the Google Docs API in the OAuth client project "
            "and confirm the authorised account can read the document"
        )
    if status == 404:
        raise ProviderError("Google document is unavailable; confirm its ID and account access")
    if status != 200:
        raise ProviderError("Unexpected Google Docs response")
    try:
        document = response.json()
        if not isinstance(document, dict) or not document.get("documentId"):
            raise ValueError("invalid document")
    except ValueError as exc:
        raise ProviderError("Google Docs did not return a valid document") from exc
    return document


def read_master_cv(settings: Settings, *, authorize: bool = False) -> dict:
    identifier = settings.google_cv_document_id
    if not identifier or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ProviderError("Set HIRINGCAFE_GOOGLE_CV_DOCUMENT_ID to the master CV document ID")
    return read_document(settings, identifier, authorize=authorize)


def read_document(settings: Settings, identifier: str, *, authorize: bool = False) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ProviderError("Invalid Google document ID")
    if settings.google_token_file.resolve() == settings.google_docs_token_file.resolve():
        raise ProviderError("Google Docs and Sheets must use separate OAuth token files")
    with google_session(
        settings.google_client_file,
        settings.google_docs_token_file,
        DOCS_SCOPE,
        authorize=authorize,
        authorize_command=AUTHORIZE,
    ) as session:
        document = request(
            lambda timeout: fetch_document(
                session,
                f"https://docs.googleapis.com/v1/documents/{identifier}",
                timeout=timeout,
            )
        )
    if document["documentId"] != identifier:
        raise ProviderError("Google Docs returned a different document ID")
    return document
