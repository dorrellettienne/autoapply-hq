import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Source = Literal["public", "saved_search", "saved_job", "talent_agent", "detail"]
Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class Job(BaseModel):
    model_config = ConfigDict(populate_by_name=True, hide_input_in_errors=True)

    hiringcafe_id: NonEmpty = Field(validation_alias=AliasChoices("hiringcafe_id", "id", "job_id"))
    employer: NonEmpty | None = Field(
        default=None, validation_alias=AliasChoices("employer", "company")
    )
    title: NonEmpty | None = None
    job_family: str | None = None
    location: str | None = None
    working_arrangement: Literal["remote", "hybrid", "onsite"] | None = Field(
        default=None, validation_alias=AliasChoices("working_arrangement", "workplaceType")
    )
    employment_type: list[str] | None = Field(
        default=None, validation_alias=AliasChoices("employment_type", "employmentTypes")
    )
    salary_minimum: Amount | None = None
    salary_maximum: Amount | None = None
    currency: str | None = None
    salary_frequency: str | None = None
    posted_at: AwareDatetime | date | None = Field(
        default=None, validation_alias=AliasChoices("posted_at", "datePosted")
    )
    discovered_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    last_verified_at: AwareDatetime | None = None
    description: str | None = None
    essential_requirements: list[str] | None = None
    desirable_requirements: list[str] | None = None
    degree_requirements: list[str] | None = None
    experience_requirements: list[str] | None = None
    minimum_years_experience: float | None = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices("minimum_years_experience", "minimumYearsExperience"),
    )
    requirements_summary: str | None = Field(
        default=None, validation_alias=AliasChoices("requirements_summary", "requirementsSummary")
    )
    hiringcafe_url: HttpUrl | None = Field(
        default=None, validation_alias=AliasChoices("hiringcafe_url", "job_url")
    )
    application_url: HttpUrl | None = Field(
        default=None, validation_alias=AliasChoices("application_url", "applyUrl")
    )
    canonical_application_url: HttpUrl | None = None
    employer_requisition_id: NonEmpty | None = None
    requisition_verified: bool = False
    discovery_source: Source
    availability: Literal["open", "closed", "unknown"] = "unknown"
    processing_status: Literal["discovered", "priority", "secondary", "excluded"] = "discovered"
    suitability_score: Annotated[int, Field(strict=True, ge=0, le=100)] | None = None
    skills_gaps: list[str] | None = None
    manual_overrides: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def separate_board_and_employer_links(cls, data):
        if not isinstance(data, dict):
            return data
        from urllib.parse import urlsplit

        target = data.get("application_url") or data.get("applyUrl")
        board = data.get("applyUrl") or target
        if board and urlsplit(str(board)).hostname in {"hiringcafe.com", "www.hiringcafe.com"}:
            parsed = urlsplit(str(board))
            if parsed.username or parsed.password:
                raise ValueError("URLs containing credentials are unsupported")
            employer = target
            if employer and urlsplit(str(employer)).hostname in {
                "hiringcafe.com", "www.hiringcafe.com"
            }:
                employer = None
            return {
                **data,
                "hiringcafe_url": data.get("hiringcafe_url") or data.get("job_url") or board,
                "application_url": employer,
            }
        return data

    @model_validator(mode="before")
    @classmethod
    def compensation_fields(cls, data):
        if isinstance(data, dict) and isinstance(data.get("compensation"), dict):
            compensation = data["compensation"]
            return {
                "salary_minimum": compensation.get("minimum"),
                "salary_maximum": compensation.get("maximum"),
                "currency": compensation.get("currency"),
                "salary_frequency": compensation.get("frequency"),
                **data,
            }
        return data

    @field_validator("salary_minimum", "salary_maximum", mode="before")
    @classmethod
    def parse_amount(cls, value):
        if isinstance(value, str):
            match = re.fullmatch(r"£?([\d,]+(?:\.\d+)?)\s*([kK])?", value.strip())
            if match:
                return Decimal(match[1].replace(",", "")) * (1000 if match[2] else 1)
        return value

    @field_validator("working_arrangement", "salary_frequency", mode="before")
    @classmethod
    def casefold_value(cls, value):
        return value.strip().casefold() if isinstance(value, str) else value

    @field_validator("hiringcafe_url", "application_url", "canonical_application_url")
    @classmethod
    def public_url(cls, value, info):
        if value and (value.username or value.password):
            raise ValueError("URLs containing credentials are unsupported")
        if value and info.field_name == "hiringcafe_url":
            if value.host not in {"hiringcafe.com", "www.hiringcafe.com"}:
                raise ValueError("expected a hiringcafe.com URL")
        return value

    @model_validator(mode="after")
    def salary_bounds(self):
        if self.salary_minimum is not None and self.salary_maximum is not None:
            if self.salary_minimum > self.salary_maximum:
                raise ValueError("salary minimum exceeds maximum")
        return self


def parse_vacancy(row: dict, source: Source) -> Job:
    """Normalise a vacancy using the same aliases regardless of transport."""
    vacancy = {
        field: value
        for field, value in row.items()
        if field not in {"manual_overrides", "processing_status"}
    }
    return Job.model_validate({**vacancy, "discovery_source": source})
