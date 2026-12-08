"""Read-only Google Sheets API access for a locally authorised OAuth desktop client."""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from ..config import Settings
from ..models.handoff import QUEUE_TAB
from .google_oauth import google_session
from .hiringcafe import ProviderError, TransientProviderError, request

READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"


def retry_delay(value: str | None) -> float | None:
    if not value:
        return None
    if value.isdecimal():
        return int(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


def fetch_values(session, url: str, *, timeout: float, formatted: bool = False) -> list[list]:
    from google.auth.exceptions import RefreshError, TransportError
    from requests.exceptions import ConnectionError as RequestsConnectionError
    from requests.exceptions import RequestException, Timeout

    try:
        response = session.get(
            url,
            params={"valueRenderOption": "FORMATTED_VALUE" if formatted else "UNFORMATTED_VALUE"},
            timeout=timeout,
            allow_redirects=False,
        )
    except (RequestsConnectionError, Timeout, TransportError) as exc:
        raise TransientProviderError() from exc
    except RefreshError as exc:
        if exc.retryable:
            raise TransientProviderError() from exc
        raise ProviderError(
            "Google OAuth refresh failed; run check-google-connection --authorize"
        ) from exc
    except RequestException as exc:
        raise ProviderError("Google Sheets request failed") from exc

    status = response.status_code
    if status == 429 or 500 <= status < 600:
        raise TransientProviderError(retry_delay(response.headers.get("Retry-After")))
    if status == 401:
        raise ProviderError(
            "Google OAuth authorisation failed; run check-google-connection --authorize"
        )
    if status == 403:
        try:
            reasons = response.json()["error"]["errors"]
            if any(
                item.get("reason") in {"rateLimitExceeded", "userRateLimitExceeded"}
                for item in reasons
            ):
                raise TransientProviderError(retry_delay(response.headers.get("Retry-After")))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        raise ProviderError(
            "Google Sheets access denied; check API enablement and spreadsheet access"
        )
    if status == 404:
        raise ProviderError("Google spreadsheet unavailable; check its ID and your account access")
    if status == 400:
        if formatted:
            raise ProviderError("Google Sheets rejected the requested range; check the tab name")
        raise ProviderError(
            "Google Sheets rejected the queue range; verify the HiringCafe Queue tab"
        )
    if status != 200:
        raise ProviderError("Unexpected Google Sheets response")
    try:
        payload = response.json()
        values = payload.get("values", []) if isinstance(payload, dict) else None
        if not isinstance(values, list) or any(not isinstance(row, list) for row in values):
            raise ValueError("invalid values")
    except ValueError as exc:
        raise ProviderError("Invalid Google Sheets values response") from exc
    return values


def read_queue(
    settings: Settings, *, authorize: bool = False, header_only: bool = False
) -> list[list]:
    spreadsheet = settings.google_spreadsheet_id
    if not spreadsheet or not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet):
        raise ProviderError("Set HIRINGCAFE_GOOGLE_SPREADSHEET_ID to the spreadsheet ID")
    cells = "A1:I1" if header_only else "A1:I"
    return read_sheet_range(settings, spreadsheet, f"'{QUEUE_TAB}'!{cells}", authorize=authorize)


def read_sheet_range(settings, spreadsheet, cells, *, authorize=False, formatted=False):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet):
        raise ProviderError("Invalid spreadsheet ID")
    range_name = quote(cells, safe="")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}/values/{range_name}"
    with google_session(
        settings.google_client_file,
        settings.google_token_file,
        READONLY_SCOPE,
        authorize=authorize,
        authorize_command="check-google-connection --authorize",
    ) as session:
        if formatted:
            return request(
                lambda timeout: fetch_values(session, url, timeout=timeout, formatted=True)
            )
        return request(lambda timeout: fetch_values(session, url, timeout=timeout))
