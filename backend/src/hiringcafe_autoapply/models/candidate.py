"""Candidate facts and evidence, independent of any vacancy or application."""

import re
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
RecordId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,95}$")]
Verification = Literal["verified", "self_reported", "inferred", "unknown"]
Proficiency = Literal["awareness", "foundational", "practised", "demonstrated", "professional"]
SchemaVersion = Annotated[int, Field(strict=True, ge=1, le=1)]


class CandidateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Reference(CandidateModel):
    locator: Text
    label: Text | None = None


class Source(CandidateModel):
    kind: Literal["google_docs", "chatgpt_learning", "candidate", "document", "other"]
    locator: Text | None = None


class Record(CandidateModel):
    id: RecordId
    source: Source
    verification: Verification
    relevant_date: date | None = None
    updated_at: AwareDatetime
    references: list[Reference] = Field(default_factory=list)

    @field_validator("updated_at", mode="before")
    @classmethod
    def explicit_timestamp(cls, stamp):
        if not isinstance(stamp, datetime) and (not isinstance(stamp, str) or "T" not in stamp):
            raise ValueError("Expected an ISO 8601 timestamp")
        return stamp

    @field_validator("updated_at")
    @classmethod
    def normalise_timestamp(cls, stamp: datetime) -> datetime:
        return stamp.astimezone(UTC)

    @model_validator(mode="after")
    def check_provenance(self):
        if self.verification == "verified" and not (self.source.locator or self.references):
            raise ValueError("A verified record requires a traceable source or reference")
        return self


class Profile(Record):
    kind: Literal["profile"]
    id: Literal["profile"]
    full_name: Text | None = None
    email: Text | None = None
    phone: Text | None = None
    location: Text | None = None
    portfolio: list[Reference] | None = None
    professional_headline: Text | None = None
    professional_summary: Text | None = None

    @field_validator("email")
    @classmethod
    def contact_email(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Expected an email address")
        return value


class Period(Record):
    started_on: date | None = None
    ended_on: date | None = None
    date_text: Text | None = None

    @model_validator(mode="after")
    def chronological(self):
        if self.started_on and self.ended_on and self.ended_on < self.started_on:
            raise ValueError("End date precedes start date")
        return self


class Employment(Period):
    kind: Literal["employment"]
    employer: Text
    title: Text
    location: Text | None = None


class Education(Period):
    kind: Literal["education"]
    institution: Text
    qualification: Text
    subject: Text | None = None
    result: Text | None = None


class Certification(Record):
    kind: Literal["certification"]
    name: Text
    issuer: Text | None = None
    credential_id: Text | None = None
    expires_on: date | None = None
    date_text: Text | None = None


class Project(Period):
    kind: Literal["project"]
    name: Text
    context: Literal["personal_project", "academic_learning", "professional_experience"] | None = (
        None
    )
    description: Text | None = None


class Contribution(Record):
    kind: Literal["responsibility", "achievement"]
    parent_id: RecordId
    statement: Text


class Programme(Period):
    kind: Literal["learning_programme"]
    name: Text
    duration_weeks: Annotated[int, Field(strict=True, gt=0)] | None = None


class Session(Record):
    kind: Literal["learning_session"]
    programme_id: RecordId
    title: Text
    status: Literal["planned", "in_progress", "completed"]
    completed_on: date | None = None
    not_yet_demonstrated: list[Text] | None = None

    @model_validator(mode="after")
    def completion(self):
        if (self.status == "completed") != (self.completed_on is not None):
            raise ValueError("Only completed sessions require an explicit completion date")
        return self


class SkillEvidence(Record):
    kind: Literal["skill_evidence"]
    context: Literal["personal_project", "academic_learning", "professional_experience"]
    method: Literal["direct", "tutorial", "ai_generated", "other"]
    description: Text
    activity_id: RecordId | None = None


class Skill(Record):
    kind: Literal["skill"]
    name: Text
    proficiency: Proficiency | None = None
    evidence_ids: list[RecordId] = Field(default_factory=list)


class Preferences(Record):
    kind: Literal["preferences"]
    locations: list[Text] | None = None
    arrangements: list[Literal["hybrid", "remote", "onsite"]] | None = None
    desired_roles: list[Text] | None = None
    minimum_annual_gbp: Annotated[int, Field(strict=True, ge=0)] | None = None
    constraints: list[Text] | None = None


class ApplicationAnswer(Record):
    kind: Literal["application_answer"]
    question: Text
    answer: Text | None = None
    evidence_ids: list[RecordId] = Field(default_factory=list)


class Eligibility(Record):
    kind: Literal["eligibility"]
    jurisdiction: Text
    right_to_work: Annotated[bool, Field(strict=True)] | None = None
    requires_sponsorship: Annotated[bool, Field(strict=True)] | None = None
    restrictions: list[Text] | None = None


class Statement(Record):
    kind: Literal["statement"]
    text: Text
    evidence_ids: list[RecordId] = Field(default_factory=list)


CandidateRecord = Annotated[
    Profile
    | Employment
    | Education
    | Certification
    | Project
    | Contribution
    | Programme
    | Session
    | SkillEvidence
    | Skill
    | Preferences
    | ApplicationAnswer
    | Eligibility
    | Statement,
    Field(discriminator="kind"),
]


class LearningProject(Project):
    context: Literal["personal_project", "academic_learning"] | None = None


class LearningAchievement(Contribution):
    kind: Literal["achievement"]


class LearningSkillEvidence(SkillEvidence):
    context: Literal["personal_project", "academic_learning"]


class LearningSkill(Skill):
    proficiency: Literal["awareness", "foundational", "practised", "demonstrated"] | None = None


LearningRecord = Annotated[
    Programme
    | Session
    | LearningProject
    | LearningAchievement
    | LearningSkillEvidence
    | LearningSkill,
    Field(discriminator="kind"),
]


class CandidateBundle(CandidateModel):
    version: SchemaVersion
    records: list[CandidateRecord]

    @model_validator(mode="after")
    def unique_ids(self):
        records = {}
        for record in self.records:
            if records.setdefault(record.id, record) != record:
                raise ValueError("Bundle contains conflicting records for one ID")
        return self


class LearningBundle(CandidateModel):
    version: SchemaVersion
    programme_id: RecordId
    records: list[LearningRecord]

    @model_validator(mode="after")
    def one_programme(self):
        for record in self.records:
            if isinstance(record, Programme) and record.id != self.programme_id:
                raise ValueError("Handoff contains a different learning programme")
            if isinstance(record, Session) and record.programme_id != self.programme_id:
                raise ValueError("Handoff contains a session for a different programme")
        return self


def validate_catalog(records: dict[str, CandidateRecord]) -> None:
    """Validate links and proficiency against the effective candidate catalog."""

    def linked(record_id: str, *types: type[Record]) -> Record:
        record = records.get(record_id)
        if not isinstance(record, types):
            raise ValueError("Candidate evidence link is missing or has the wrong record kind")
        return record

    for record in records.values():
        if isinstance(record, Contribution):
            linked(record.parent_id, Employment, Project)
        elif isinstance(record, Session):
            linked(record.programme_id, Programme)
        elif isinstance(record, SkillEvidence) and record.activity_id is not None:
            activity = linked(record.activity_id, Employment, Education, Project, Session)
            if (
                isinstance(activity, Project)
                and activity.context
                and record.context != activity.context
            ):
                raise ValueError("Skill evidence and project context differ")
            if isinstance(activity, Employment) and record.context != "professional_experience":
                raise ValueError("Employment evidence must use professional experience context")
            if isinstance(activity, (Education, Session)) and record.context != "academic_learning":
                raise ValueError("Learning evidence must use academic learning context")
        elif isinstance(record, Skill):
            evidence = [linked(ref, SkillEvidence) for ref in record.evidence_ids]
            if record.proficiency is not None and not evidence:
                raise ValueError("A proficiency classification requires linked skill evidence")
            if record.proficiency in {"demonstrated", "professional"}:
                direct = [
                    e for e in evidence if e.verification == "verified" and e.method == "direct"
                ]
                if record.proficiency == "professional":
                    direct = [
                        e
                        for e in direct
                        if e.context == "professional_experience"
                        and isinstance(activity := records.get(e.activity_id), Employment)
                        and activity.verification == "verified"
                    ]
                if not direct:
                    raise ValueError(
                        "Proficiency requires verified direct evidence in that context"
                    )
        elif isinstance(record, (ApplicationAnswer, Statement)):
            for ref in record.evidence_ids:
                linked(
                    ref,
                    Employment,
                    Education,
                    Certification,
                    Project,
                    Contribution,
                    Session,
                    SkillEvidence,
                    Skill,
                    Eligibility,
                )
