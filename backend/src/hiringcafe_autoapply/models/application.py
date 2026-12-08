"""Local application workflow and portable materials contracts."""

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .job import Job

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Score = Annotated[int, Field(strict=True, ge=0, le=100)]
Priority = Annotated[int, Field(strict=True, ge=-100, le=100)]
History = Literal["unknown", "clear", "previously_submitted", "submission_unverified"]
MaterialKind = Literal["cv", "cover_letter", "application_answers"]
Version = Annotated[int, Field(strict=True, ge=1, le=1)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class State(StrEnum):
    ASSESSMENT_REQUIRED = "assessment_required"
    QUEUED = "queued"
    PREPARING = "preparing_materials"
    MATERIALS_READY = "materials_ready"
    NEEDS_INPUT = "needs_input"
    REVIEW = "ready_for_review"
    APPROVED = "approved_for_submission"
    SUBMITTING = "submission_in_progress"
    SUBMITTED = "submitted"
    UNVERIFIED = "submission_unverified"
    FAILED = "failed"
    WITHDRAWN = "withdrawn"
    CLOSED = "closed"


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class Application(Contract):
    id: int
    hiringcafe_id: Text
    state: State
    history_status: History = "unknown"
    history_reference: Text | None = None
    candidate_fingerprint: Digest | None = None
    manual_priority: Priority | None = None
    manual_score: Score | None = None
    materials_version: int | None = None
    materials_fingerprint: Digest | None = None
    approved_version: int | None = None
    approved_fingerprint: Digest | None = None


class Assessment(Contract):
    score: Score | None = None
    skills_gaps: list[str] | None = None
    reason: Literal["current", "missing", "stale", "conflicting", "undated"]
    observations: list[dict] = Field(default_factory=list)


class Evidence(Contract):
    id: Text
    verification: Literal["verified", "self_reported"]
    record: dict


class Question(Contract):
    id: Text
    prompt: Text
    required: bool = True


class PreparationRequest(Contract):
    version: Version = 1
    request_id: Digest
    request_fingerprint: Digest
    application_id: int
    vacancy: Job
    candidate_fingerprint: Digest | None
    evidence: list[Evidence]
    requested_materials: list[MaterialKind] = Field(min_length=1)
    questions: list[Question]
    hosted_instructions: Text | None = None

    @model_validator(mode="after")
    def validate_request(self):
        exclude = {"request_id", "request_fingerprint"}
        if self.hosted_instructions is None:
            exclude.add("hosted_instructions")
        body = self.model_dump(mode="json", exclude=exclude)
        if (
            self.request_id != self.request_fingerprint
            or fingerprint(body) != self.request_fingerprint
        ):
            raise ValueError("Preparation request fingerprint does not match its content")
        for values in (
            [item.id for item in self.evidence],
            [item.id for item in self.questions],
            self.requested_materials,
        ):
            if len(values) != len(set(values)):
                raise ValueError("Preparation request contains duplicate entries")
        if any(
            item.record.get("id") != item.id or item.record.get("verification") != item.verification
            for item in self.evidence
        ):
            raise ValueError("Evidence identity or verification does not match the record")
        if bool(self.questions) != ("application_answers" in self.requested_materials):
            raise ValueError(
                "Questions and the application_answers material must be requested together"
            )
        return self


class Answer(Contract):
    question_id: Text
    text: Text
    evidence_ids: list[Text] = Field(default_factory=list)


class PreparationResponse(Contract):
    version: Version = 1
    source_request_id: Digest
    cv_content: Text | None = None
    cover_letter: Text | None = None
    answers: list[Answer] = Field(default_factory=list)
    evidence_ids: list[Text] = Field(default_factory=list)
    unknown_question_ids: list[Text] = Field(default_factory=list)
    unsupported_claim_warnings: list[Text] = Field(default_factory=list)

    def validate_against(self, request: PreparationRequest) -> None:
        if self.source_request_id != request.request_id:
            raise ValueError("Response belongs to another preparation request")
        requested = set(request.requested_materials)
        if (
            (self.cv_content and "cv" not in requested)
            or (self.cover_letter and "cover_letter" not in requested)
            or (self.answers and "application_answers" not in requested)
        ):
            raise ValueError("Response includes unrequested material")
        evidence = set(self.evidence_ids)
        for answer in self.answers:
            evidence.update(answer.evidence_ids)
        if evidence - {item.id for item in request.evidence}:
            raise ValueError("Response references evidence outside the preparation request")
        answered = [answer.question_id for answer in self.answers] + self.unknown_question_ids
        if len(answered) != len(set(answered)) or set(answered) - {q.id for q in request.questions}:
            raise ValueError("Response contains duplicate or unknown application questions")
        if {q.id for q in request.questions if q.required} - set(answered):
            raise ValueError("Response omits required questions without marking them unknown")
