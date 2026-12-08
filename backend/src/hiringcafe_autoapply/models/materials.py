"""Integrity and evidence contracts for hosted materials and ATS handoffs."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, JsonValue, model_serializer, model_validator

from .application import (
    Contract,
    Digest,
    PreparationRequest,
    PreparationResponse,
    Text,
    fingerprint,
)

Percentage = Annotated[float, Field(strict=True, ge=0, le=100)]


class Claim(Contract):
    text: Text
    evidence_ids: list[Text] = Field(min_length=1)


class HostedDraft(PreparationResponse):
    claim_evidence: list[Claim] = Field(min_length=1)

    def validate_against(self, request: PreparationRequest) -> None:
        super().validate_against(request)
        available = {e.id for e in request.evidence}
        statements = {
            line.strip().removeprefix("- ").strip()
            for material in (self.cv_content, self.cover_letter, *(a.text for a in self.answers))
            if material
            for line in material.splitlines()
            if line.strip()
        }
        seen = set()
        for claim in self.claim_evidence:
            if claim.text not in statements or claim.text in seen:
                raise ValueError("A mapped claim must match a distinct line of the response")
            if set(claim.evidence_ids) - available:
                raise ValueError("A mapped claim references evidence outside the request")
            seen.add(claim.text)
        if not statements:
            raise ValueError("Hosted materials must contain reviewable material")


class HostedResponse(HostedDraft):
    response_fingerprint: Digest

    @model_validator(mode="after")
    def validate_fingerprint(self):
        body = self.model_dump(mode="json", exclude={"response_fingerprint"})
        if self.response_fingerprint != fingerprint(body):
            raise ValueError("Hosted response fingerprint does not match its content")
        return self


def seal(draft: HostedDraft) -> HostedResponse:
    body = draft.model_dump(mode="json")
    return HostedResponse.model_validate(body | {"response_fingerprint": fingerprint(body)})


def parse_response(data: dict) -> PreparationResponse:
    if isinstance(data, dict) and "native_document" in data:
        from .native_cv import NativeHostedResponse

        return NativeHostedResponse.model_validate(data)
    if isinstance(data, dict) and ({"response_fingerprint", "claim_evidence"} & data.keys()):
        return HostedResponse.model_validate(data)
    return PreparationResponse.model_validate(data)


class ATSStructureCheck(Contract):
    area: str | None = None
    detail: str | None = None
    fix: str | None = None
    points_lost: float | None = None
    status: str | None = None


class ATSKeywordSuggestion(Contract):
    keyword: str | None = None
    where: str | None = None


class ATSStage(Contract):
    assessed_text_fingerprint: Digest
    source_text_fingerprint: Digest
    structure_score: Percentage
    keyword_match_rate: Percentage
    matched_keywords: list[Text]
    missing_keywords: list[Text]
    recommendations: list[Text]
    structure_grade: str | None = None
    structure_checks: list[ATSStructureCheck] = Field(default_factory=list)
    keyword_suggestions: list[ATSKeywordSuggestion] = Field(default_factory=list)


class ATSBullet(Contract):
    original: str | None = None
    draft: str | None = None
    issues: list[str] = Field(default_factory=list)
    score: Percentage | None = None


class ATSBulletReview(Contract):
    average_score: Percentage
    common_issues: list[Text]
    formula: Text
    bullets: list[ATSBullet] = Field(default_factory=list)


class HybridReview(Contract):
    structure_provider: Literal["ats_resume_checker"]
    keyword_provider: Literal["python_exact_terms_v1"]
    bullet_provider: Literal["chatgpt_structured_self_review"]
    review_mode: Literal["non_independent"]
    keyword_terms: list[Text] = Field(min_length=1, max_length=60)
    reviewed_text_fingerprint: Digest
    bullet_outcome: Literal["supported", "needs_review"]
    initial_structure_receipt: Digest
    final_structure_receipt: Digest
    initial_structure_result: dict[str, JsonValue]
    final_structure_result: dict[str, JsonValue]


class ATSReport(Contract):
    version: Annotated[int, Field(strict=True, ge=1, le=3)] = 1
    provider: Literal["ats_resume_checker", "hybrid_ats"]
    source_request_id: Digest
    job_description_fingerprint: Digest
    materials_fingerprint: Digest
    initial: ATSStage
    final: ATSStage
    bullet_review: ATSBulletReview
    initial_assessed_at: AwareDatetime | None = None
    final_assessed_at: AwareDatetime | None = None
    hybrid_review: HybridReview | None = None

    @model_validator(mode="after")
    def assessment_order(self):
        if self.version == 1:
            if self.provider != "ats_resume_checker" or self.hybrid_review is not None:
                raise ValueError("Legacy ATS reports cannot declare hybrid provenance")
        elif (
            self.provider != "hybrid_ats"
            or self.hybrid_review is None
            or not self.initial_assessed_at
            or not self.final_assessed_at
            or self.hybrid_review.reviewed_text_fingerprint != self.final.source_text_fingerprint
            or not self.bullet_review.bullets
        ):
            raise ValueError("Hybrid ATS requires explicit provenance and complete reviews")
        if self.initial_assessed_at and self.final_assessed_at:
            if self.initial_assessed_at > self.final_assessed_at:
                raise ValueError("Final ATS assessment precedes the initial assessment")
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy(self, handler):
        value = handler(self)
        if self.version == 1:
            value.pop("hybrid_review", None)
        return value

    def canonical(self) -> dict:
        exclude = {
            name
            for name in ("initial_assessed_at", "final_assessed_at")
            if getattr(self, name) is None
        }
        return self.model_dump(mode="json", exclude=exclude)
