"""Portable provenance for a native Google Docs CV and exports."""

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import StringConstraints, model_validator

from .application import Contract, Digest, Text, fingerprint
from .materials import HostedDraft, HostedResponse

DocumentId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$")]


class CopyPlanInput(Contract):
    source_request_id: Digest
    master_document_id: DocumentId
    master_revision: Text
    source_fingerprint: Digest
    folder_id: DocumentId


class CopyIdentity(Contract):
    document_id: DocumentId
    document_url: Text
    title: Text
    folder_id: DocumentId
    mime_type: Literal["application/vnd.google-apps.document"]
    private: Literal[True]

    @model_validator(mode="after")
    def check_url(self):
        url = urlsplit(self.document_url)
        paths = {f"/document/d/{self.document_id}", f"/document/d/{self.document_id}/edit"}
        if (
            url.scheme != "https"
            or url.netloc != "docs.google.com"
            or url.path.rstrip("/") not in paths
        ):
            raise ValueError("Copy URL must identify the native Google Doc")
        return self


class NativeDocument(Contract):
    master_document_id: DocumentId
    master_revision: Text
    source_fingerprint: Digest
    copy_identity: CopyIdentity
    edited_revision: Text
    export_fingerprints: dict[Literal["docx", "pdf", "txt"], Digest]
    final_ats_fingerprint: Digest

    @model_validator(mode="after")
    def protect_master_and_exports(self):
        if self.master_document_id == self.copy_identity.document_id:
            raise ValueError("The master document cannot be the application copy")
        if self.export_fingerprints.keys() != {"docx", "pdf", "txt"}:
            raise ValueError("DOCX, PDF and plain text export fingerprints are required")
        return self


class NativeHostedResponse(HostedResponse):
    cv_content: Text
    native_document: NativeDocument


class NativeHostedDraft(HostedDraft):
    cv_content: Text
    native_document: NativeDocument


def seal_native(draft: NativeHostedDraft) -> NativeHostedResponse:
    body = draft.model_dump(mode="json")
    return NativeHostedResponse.model_validate(body | {"response_fingerprint": fingerprint(body)})
