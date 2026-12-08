"""Versioned private payloads and proposed metadata-only Sheets channels."""

from typing import Literal

from pydantic import AwareDatetime, Field, HttpUrl, JsonValue, model_validator

from .application import Contract, Digest, Score, Text, fingerprint
from .native_cv import DocumentId

RequestKind = Literal["suitability", "preparation", "screening", "tracker_update"]
ResponseStatus = Literal["completed", "blocked", "error"]
REQUEST_TAB = "Application Orchestration Requests"
RESPONSE_TAB = "Application Orchestration Responses"
REQUEST_HEADERS = (
    "schema_version",
    "request_id",
    "request_fingerprint",
    "request_kind",
    "application_id",
    "hiringcafe_id",
    "created_at",
    "payload_document_url",
    "payload_fingerprint",
    "processing_status",
)
RESPONSE_HEADERS = (
    "schema_version",
    "response_id",
    "request_id",
    "request_fingerprint",
    "response_kind",
    "published_at",
    "payload_document_url",
    "payload_fingerprint",
    "processing_status",
    "error_code",
)


class OrchestrationRequest(Contract):
    version: Literal[1] = 1
    request_id: Digest
    request_fingerprint: Digest
    kind: RequestKind
    application_id: int
    hiringcafe_id: Text
    created_at: AwareDatetime
    payload: dict[str, JsonValue]

    @model_validator(mode="after")
    def exact_request(self):
        body = self.model_dump(
            mode="json", exclude={"request_id", "request_fingerprint", "created_at"}
        )
        if self.request_id != self.request_fingerprint or self.request_id != fingerprint(body):
            raise ValueError("Orchestration request fingerprint does not match")
        return self


class OrchestrationResponse(Contract):
    version: Literal[1] = 1
    response_id: Digest
    request_id: Digest
    request_fingerprint: Digest
    kind: RequestKind
    published_at: AwareDatetime
    status: ResponseStatus
    payload: dict[str, JsonValue]
    error_code: Text | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")

    @model_validator(mode="after")
    def exact_response(self):
        body = self.model_dump(mode="json", exclude={"response_id"})
        if self.response_id != fingerprint(body):
            raise ValueError("Orchestration response fingerprint does not match")
        if (self.status == "completed") == bool(self.error_code):
            raise ValueError("Only blocked and error responses require an error code")
        return self


class LeaseGrant(Contract):
    version: Literal[1] = 1
    dispatch: dict[str, JsonValue]


class SuitabilityResponse(Contract):
    vacancy_fingerprint: Digest
    score: Score
    skills_gaps: list[Text] = Field(default_factory=list)


class ScreeningResponse(Contract):
    suggestions: dict[str, Text] = Field(default_factory=dict)
    unsupported_question_ids: list[Text] = Field(default_factory=list)
    quality_review: dict[str, JsonValue] | None = None


class TrackerReceipt(Contract):
    status_fingerprint: Digest
    evidence_url: HttpUrl


class PinnedExport(Contract):
    file_id: DocumentId
    revision_id: DocumentId
    mime_type: Text
    size: int = Field(strict=True, gt=0, le=10 * 1024 * 1024)
    sha256: Digest


class ExportManifest(Contract):
    version: Literal[1]
    dispatch_id: Digest
    application_id: int
    materials_version: int
    document_id: DocumentId
    document_revision: Text
    ats_report_fingerprint: Digest
    files: dict[Literal["docx", "pdf", "txt"], PinnedExport]

    @model_validator(mode="after")
    def exact_formats(self):
        if (
            set(self.files) != {"docx", "pdf", "txt"}
            or len({export.file_id for export in self.files.values()}) != 3
        ):
            raise ValueError("Export manifest requires three distinct DOCX, PDF and TXT files")
        return self


class PreparationEnvelope(Contract):
    native_response: dict[str, JsonValue]
    ats_report: dict[str, JsonValue]
    export_manifest: ExportManifest | None = None
