from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .job import NonEmpty, Source

QUEUE_TAB = "HiringCafe Queue"
QUEUE_COLUMNS = (
    "schema_version",
    "run_id",
    "run_timestamp",
    "record_type",
    "discovery_source",
    "query",
    "hiringcafe_id",
    "vacancy_json",
    "coverage_json",
)

VerifiedField = Literal[
    "employer",
    "title",
    "job_family",
    "location",
    "working_arrangement",
    "employment_type",
    "salary_minimum",
    "salary_maximum",
    "currency",
    "salary_frequency",
    "posted_at",
    "description",
    "essential_requirements",
    "desirable_requirements",
    "degree_requirements",
    "experience_requirements",
    "minimum_years_experience",
    "requirements_summary",
    "hiringcafe_url",
    "canonical_application_url",
    "employer_requisition_id",
    "availability",
]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SearchCoverage(ContractModel):
    discovery_source: Source
    query: NonEmpty
    status: Literal["complete", "partial", "unavailable", "not_run"]
    matches: Annotated[int, Field(strict=True, ge=0)] | None = None
    # ``bounded`` records an attempted sample; it must never be presented as
    # exhaustive coverage even when every returned row was valid.
    result_scope: Literal["exhaustive", "bounded", "unknown"] | None = None

    @model_validator(mode="after")
    def complete_requires_exhaustive(self):
        if self.status == "complete" and self.result_scope not in {None, "exhaustive"}:
            raise ValueError("Complete coverage must declare exhaustive result_scope")
        return self


class RunCoverage(ContractModel):
    vacancy_count: Annotated[int, Field(strict=True, ge=0)]
    searches: list[SearchCoverage]
    verification_limitations: list[NonEmpty]


class RunMetadata(ContractModel):
    run_id: NonEmpty
    run_timestamp: AwareDatetime
    coverage: RunCoverage

    @field_validator("run_timestamp", mode="before")
    @classmethod
    def iso_timestamp(cls, value):
        if not isinstance(value, datetime) and (not isinstance(value, str) or "T" not in value):
            raise ValueError("Expected an ISO 8601 datetime")
        return value


class HandoffRun(RunMetadata):
    # Validate each observation independently so malformed rows do not block valid jobs.
    vacancies: list[object]


class HandoffBundle(ContractModel):
    platform: Literal["hiringcafe"]
    version: Annotated[int, Field(strict=True, ge=2, le=2)]
    runs: list[HandoffRun]


class VacancyPayload(ContractModel):
    verified_fields: list[VerifiedField] = Field(default_factory=list)
    job: dict


class VacancyObservation(VacancyPayload):
    discovery_source: Source
    query: NonEmpty


class SyncReport(BaseModel):
    source: Literal["google_sheets", "json"]
    status: Literal["complete", "partial", "failed"] = "complete"
    current_coverage_status: Literal["complete", "partial", "failed"] = "partial"
    runs: list[RunMetadata] = Field(default_factory=list)
    vacancy_rows: int = 0
    imported_rows: int = 0
    unique_vacancies: int = 0
    invalid_rows: int = 0
    issues: list[str] = Field(default_factory=list)
    coverage_checks: list[dict] = Field(default_factory=list)
