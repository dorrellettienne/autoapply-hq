import logging
from collections.abc import Callable
from pathlib import Path
from time import sleep
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from ..models.job import Source
from ..models.search import SavedSearch, SearchPage

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Provider failure safe to report without exposing the response."""


class TransientProviderError(ProviderError):
    def __init__(self, retry_after: float | None = None):
        super().__init__("Temporary provider failure")
        self.retry_after = retry_after


class HiringCafeProvider(Protocol):
    def saved_searches(self, *, timeout: float) -> list[SavedSearch]: ...

    def queries(self, source: Source) -> list[str]: ...

    def page(
        self, source: Source, query: str, cursor: str | None, *, timeout: float
    ) -> SearchPage: ...

    def detail(self, job_id: str, *, timeout: float) -> dict: ...


def request[T](operation: Callable[[float], T], *, wait: Callable[[float], None] = sleep) -> T:
    """Retry transient failures up to three attempts with a per-attempt timeout."""
    for attempt in range(3):
        try:
            return operation(15)
        except (TimeoutError, ConnectionError, TransientProviderError) as exc:
            retry_after = getattr(exc, "retry_after", None)
            delay = max(2**attempt, retry_after or 0)
            if attempt == 2 or delay > 60:
                raise ProviderError("Provider unavailable or rate limited; retry later") from exc
            logger.warning("Retrying temporary provider failure in %g seconds", delay)
            wait(delay)
    raise AssertionError("Unreachable retry state")


class ImportBundle(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    platform: Literal["hiringcafe"]
    version: Literal[1]
    saved_searches: list[SavedSearch] = []
    pages: list[SearchPage]


class JsonHiringCafeProvider:
    """Read a local snapshot of authorised HiringCafe results."""

    def __init__(self, path: Path):
        try:
            self.bundle = ImportBundle.model_validate_json(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValidationError) as exc:
            raise ProviderError("Cannot read a valid HiringCafe import bundle") from exc
        self.pages = {}
        for page in self.bundle.pages:
            key = (page.source, page.query, page.cursor)
            if key in self.pages:
                raise ProviderError("Import bundle contains a repeated page key")
            self.pages[key] = page

    def saved_searches(self, *, timeout: float) -> list[SavedSearch]:
        return self.bundle.saved_searches

    def queries(self, source: Source) -> list[str]:
        return list(dict.fromkeys(query for kind, query, _ in self.pages if kind == source))

    def page(self, source: Source, query: str, cursor: str | None, *, timeout: float) -> SearchPage:
        try:
            return self.pages[source, query, cursor]
        except KeyError as exc:
            raise ProviderError("Requested HiringCafe page is absent from the bundle") from exc

    def detail(self, job_id: str, *, timeout: float) -> dict:
        page = self.page("detail", job_id, None, timeout=timeout)
        if len(page.jobs) != 1 or not isinstance(page.jobs[0], dict):
            raise ProviderError("Expected one vacancy in the detail page")
        return page.jobs[0]
