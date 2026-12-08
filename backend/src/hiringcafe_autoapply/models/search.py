from pydantic import BaseModel, ConfigDict

from .job import Job, NonEmpty, Source


class SavedSearch(BaseModel):
    name: NonEmpty
    filters: list[dict[str, str]] = []
    search_url: str | None = None


class SearchPage(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    source: Source
    query: NonEmpty
    cursor: NonEmpty | None = None
    next_cursor: NonEmpty | None = None
    complete: bool = False
    jobs: list[object]


class DiscoveryReport(BaseModel):
    counts: dict[str, int]
    incomplete: list[str]
    invalid_rows: int = 0
    jobs: list[Job] = []
