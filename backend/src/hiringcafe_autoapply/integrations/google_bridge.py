"""Explicit, file-scoped Google bridge primitives. External mutation is opt-in."""

import hashlib
import json
import re
from contextlib import contextmanager
from urllib.parse import quote
from uuid import uuid4

from .google_oauth import google_session
from .hiringcafe import ProviderError

SCOPE = "https://www.googleapis.com/auth/drive.file"
DOC = "application/vnd.google-apps.document"
BOOK = "application/vnd.google-apps.spreadsheet"
FOLDER = "application/vnd.google-apps.folder"
MIMES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "txt": "text/plain",
}
DRIVE = "https://www.googleapis.com/drive/v3/files"
DOCS = "https://docs.googleapis.com/v1/documents"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
BOOK_NAME = "HiringCafe Private Orchestration"
EXPORT_SLOT_SEED = b"HiringCafe reserved export slot\n"


def file_id(value):
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ProviderError("Configure valid authorised bridge file IDs")
    return value


@contextmanager
def bridge_session(settings, *, authorize=False, select_master=False):
    scoped = {settings.bridge_client_file.resolve(), settings.bridge_token_file.resolve()}
    if len(scoped) != 2 or scoped.intersection(
        {
            settings.google_client_file.resolve(),
            settings.google_token_file.resolve(),
            settings.google_docs_token_file.resolve(),
        }
    ):
        raise ProviderError("Bridge OAuth client and token must be separate from read-only files")
    with google_session(
        settings.bridge_client_file,
        settings.bridge_token_file,
        SCOPE,
        authorize=authorize,
        authorize_command="bridge-check --authorize",
        authorization_options={
            "trigger_onepick": "true",
            "file_ids": file_id(settings.google_cv_document_id),
        }
        if select_master
        else None,
    ) as session:
        yield session


@contextmanager
def connect_bridge(settings, *, authorize=False):
    with bridge_session(settings, authorize=authorize) as session:
        yield GoogleBridge(session, settings)


class GoogleBridge:
    def __init__(self, session, settings):
        self.session = session
        self.book = file_id(settings.bridge_workbook_id)
        self.folder = file_id(settings.bridge_folder_id)
        self.forbidden = {
            settings.google_spreadsheet_id,
            settings.application_tracker_spreadsheet_id,
            settings.google_cv_document_id,
        }
        if self.book == self.folder or {self.book, self.folder} & self.forbidden:
            raise ProviderError("Bridge workbook and folder must be distinct from protected files")

    def call(self, method, url, *, binary=False, **options):
        from google.auth.exceptions import RefreshError, TransportError
        from requests.exceptions import RequestException

        try:
            result = self.session.request(method, url, timeout=25, allow_redirects=False, **options)
            if not 200 <= result.status_code < 300:
                raise ProviderError(f"Bridge Google API returned HTTP {result.status_code}")
            return result.content if binary else result.json()
        except RefreshError as exc:
            raise ProviderError(
                "Bridge Google OAuth refresh failed; run bridge-check --authorize"
            ) from exc
        except (TransportError, RequestException, ValueError) as exc:
            raise ProviderError("Bridge Google API outcome could not be verified") from exc

    def private(self, identifier, mime, *, in_folder=False):
        info = self.call(
            "GET",
            f"{DRIVE}/{file_id(identifier)}",
            params={
                "fields": (
                    "id,name,mimeType,parents,trashed,ownedByMe,shared,permissions(type,role)"
                ),
            },
        )
        if (
            info.get("id") != identifier
            or info.get("mimeType") != mime
            or info.get("trashed")
            or info.get("ownedByMe") is not True
            or info.get("shared") is not False
            or info.get("permissions") != [{"type": "user", "role": "owner"}]
            or (in_folder and info.get("parents") != [self.folder])
        ):
            raise ProviderError(
                "Bridge requires an owner-only file of the expected type and location"
            )
        return info

    def check(self):
        if self.private(self.book, BOOK).get("name") != BOOK_NAME:
            raise ProviderError("Dedicated workbook title does not match the bridge configuration")
        self.private(self.folder, FOLDER)

    def tabs(self):
        data = self.call("GET", f"{SHEETS}/{self.book}", params={"fields": "sheets(properties)"})
        return {s["properties"]["title"]: s["properties"]["sheetId"] for s in data["sheets"]}

    def init_tabs(self, channels):
        self.check()
        tabs = self.tabs()
        if set(channels).issubset(tabs):
            for name, header in channels.items():
                self.check_header(name, header)
            return
        if set(tabs).intersection(channels):
            raise ProviderError("Partially initialised bridge requires review")
        commands = []
        next_id = max(tabs.values(), default=0) + 1
        for tab, header in channels.items():
            commands.extend(
                [
                    {"addSheet": {"properties": {"sheetId": next_id, "title": tab}}},
                    {
                        "updateCells": {
                            "start": {"sheetId": next_id},
                            "rows": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": cell}}
                                        for cell in header
                                    ]
                                }
                            ],
                            "fields": "userEnteredValue",
                        }
                    },
                ]
            )
            next_id += 1
        self.call("POST", f"{SHEETS}/{self.book}:batchUpdate", json={"requests": commands})
        for name, header in channels.items():
            self.check_header(name, header)

    def values(self, tab, cells):
        target = quote(f"'{tab}'!{cells}", safe="")
        return self.call(
            "GET",
            f"{SHEETS}/{self.book}/values/{target}",
            params={"valueRenderOption": "UNFORMATTED_VALUE"},
        ).get("values", [])

    def check_header(self, tab, header):
        if self.values(tab, "A1:Z1") != [list(header)]:
            raise ProviderError("Bridge tab header does not match its contract")

    def put_row(self, tab, row_number, cells):
        span = f"A{row_number}:Z{row_number}"
        current = self.values(tab, span)
        if current == [cells]:
            return
        if any(any(row) for row in current):
            raise ProviderError("Reserved bridge row is occupied by a different record")
        target = quote(f"'{tab}'!{span}", safe="")
        self.call(
            "PUT",
            f"{SHEETS}/{self.book}/values/{target}",
            params={"valueInputOption": "RAW"},
            json={"values": [cells]},
        )
        if self.values(tab, span) != [cells]:
            raise ProviderError("Published bridge row could not be verified")

    def find_operation(self, key):
        data = self.call(
            "GET",
            DRIVE,
            params={
                "q": (
                    f"trashed = false and '{self.folder}' in parents and "
                    f"appProperties has {{ key='bridge_operation' and value='{key}' }}"
                ),
                "fields": "nextPageToken,files(id)",
                "pageSize": 100,
            },
        )
        if data.get("nextPageToken") or len(data["files"]) > 1:
            raise ProviderError("Bridge operation has ambiguous file matches")
        return data["files"][0]["id"] if data["files"] else None

    def create_document(self, key, title, source=None):
        self.private(self.folder, FOLDER)
        body = {"name": title, "parents": [self.folder], "appProperties": {"bridge_operation": key}}
        if source:
            identifier = self.call(
                "POST", f"{DRIVE}/{file_id(source)}/copy", json=body, params={"fields": "id"}
            )["id"]
        else:
            identifier = self.call(
                "POST", DRIVE, json=body | {"mimeType": DOC}, params={"fields": "id"}
            )["id"]
        self.private(identifier, DOC, in_folder=True)
        return identifier

    def create_export_slot(self, key, title, mime, content=EXPORT_SLOT_SEED):
        self.private(self.folder, FOLDER)
        metadata = {
            "name": title,
            "mimeType": mime,
            "parents": [self.folder],
            "appProperties": {"bridge_operation": key},
        }
        boundary = uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
            + json.dumps(metadata).encode()
            + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode()
            + content
            + f"\r\n--{boundary}--\r\n".encode()
        )
        return self.call(
            "POST",
            "https://www.googleapis.com/upload/drive/v3/files",
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            params={"uploadType": "multipart", "fields": "id"},
            data=body,
        )["id"]

    def capture_native_exports(self, identifier, revision):
        self.private(identifier, DOC, in_folder=True)
        if self.document(identifier).get("revisionId") != revision:
            raise ProviderError("Native CV revision changed before local capture")
        blobs = {
            extension: self.call(
                "GET", f"{DRIVE}/{identifier}/export", params={"mimeType": mime}, binary=True
            )
            for extension, mime in MIMES.items()
        }
        if self.document(identifier).get("revisionId") != revision:
            raise ProviderError("Native CV revision changed during local capture")
        return blobs

    def pinned_export(self, sealed):
        identifier = file_id(sealed.file_id)
        revision = file_id(sealed.revision_id)
        self.private(identifier, sealed.mime_type, in_folder=True)
        url = f"{DRIVE}/{identifier}"
        revision_url = f"{url}/revisions/{revision}"
        fields = {"fields": "id,mimeType,size,keepForever"}

        def verify_metadata(metadata):
            if (
                metadata.get("id") != revision
                or metadata.get("mimeType") != sealed.mime_type
                or str(metadata.get("size")) != str(sealed.size)
            ):
                raise ProviderError("Export revision metadata does not match the sealed manifest")

        def verify_bytes(data):
            if (
                data == EXPORT_SLOT_SEED
                or len(data) != sealed.size
                or hashlib.sha256(data).hexdigest() != sealed.sha256
            ):
                raise ProviderError("Export bytes do not match the sealed manifest")

        def check_head():
            if (
                self.call("GET", url, params={"fields": "headRevisionId"}).get("headRevisionId")
                != revision
            ):
                raise ProviderError("Export upload revision changed before pinning")

        metadata = self.call("GET", revision_url, params=fields)
        verify_metadata(metadata)
        if metadata.get("keepForever") is not True:
            check_head()
            verify_bytes(self.call("GET", url, params={"alt": "media"}, binary=True))
            check_head()
            metadata = self.call("PATCH", revision_url, params=fields, json={"keepForever": True})
            verify_metadata(metadata)
            if metadata.get("keepForever") is not True:
                raise ProviderError("Export revision pin could not be verified")
        content = self.call("GET", revision_url, params={"alt": "media"}, binary=True)
        verify_bytes(content)
        self.private(identifier, sealed.mime_type, in_folder=True)
        return content

    def document(self, identifier):
        return self.call(
            "GET", f"{DOCS}/{file_id(identifier)}", params={"includeTabsContent": "true"}
        )

    def text(self, identifier):
        from ..services.master_cv import read_paragraphs

        return "\n".join(row["text"] for row in read_paragraphs(self.document(identifier)))

    def payload(self, identifier, body):
        from ..models.application import fingerprint
        from ..services.master_cv import read_paragraphs

        document = self.document(identifier)
        current = "\n".join(row["text"] for row in read_paragraphs(document))
        if current:
            if fingerprint(json.loads(current)) != fingerprint(body):
                raise ProviderError("Private bridge payload differs from its reserved envelope")
            return
        revision = document.get("revisionId")
        if not revision:
            raise ProviderError("Bridge payload document revision is unavailable")
        self.call(
            "POST",
            f"{DOCS}/{identifier}:batchUpdate",
            json={
                "writeControl": {"requiredRevisionId": revision},
                "requests": [
                    {
                        "insertText": {
                            "location": {"index": 1},
                            "text": json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                        }
                    }
                ],
            },
        )
        if fingerprint(json.loads(self.text(identifier))) != fingerprint(body):
            raise ProviderError("Private bridge payload could not be verified")


def bootstrap(session, repo, settings):
    """Create bridge-owned files without granting access to existing tracker files."""
    from types import SimpleNamespace

    placeholder = SimpleNamespace(
        bridge_workbook_id="bootstrap-book",
        bridge_folder_id="bootstrap-folder",
        google_spreadsheet_id=settings.google_spreadsheet_id,
        application_tracker_spreadsheet_id=settings.application_tracker_spreadsheet_id,
        google_cv_document_id=settings.google_cv_document_id,
    )
    client = GoogleBridge(session, placeholder)
    targets = {}
    for label, title, mime in (
        ("folder", "HiringCafe Private Bridge Payloads", FOLDER),
        ("workbook", BOOK_NAME, BOOK),
    ):
        key = hashlib.sha256(f"hiringcafe-bridge-bootstrap-v1:{label}".encode()).hexdigest()
        with repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT file_id FROM bridge_operations WHERE operation_key=?", (key,)
            ).fetchone()
            if prior is None:
                db.execute("INSERT INTO bridge_operations VALUES (?,NULL)", (key,))
        if prior is None:
            identifier = client.call(
                "POST",
                DRIVE,
                json={
                    "name": title,
                    "mimeType": mime,
                    "appProperties": {"bridge_operation": key},
                },
                params={"fields": "id"},
            )["id"]
        elif prior[0]:
            identifier = prior[0]
        else:
            data = client.call(
                "GET",
                DRIVE,
                params={
                    "q": (
                        "trashed=false and appProperties has "
                        f"{{key='bridge_operation' and value='{key}'}}"
                    ),
                    "fields": "files(id),nextPageToken",
                },
            )
            if data.get("nextPageToken") or len(data["files"]) != 1:
                raise ProviderError(
                    "Bridge bootstrap outcome is uncertain; do not create another file"
                )
            identifier = data["files"][0]["id"]
        if identifier in client.forbidden or client.private(identifier, mime).get("name") != title:
            raise ProviderError("Bridge bootstrap recovered an unexpected file")
        with repo.db as db:
            db.execute(
                "UPDATE bridge_operations SET file_id=? WHERE operation_key=?", (identifier, key)
            )
        targets[f"bridge_{label}_id"] = identifier
    return targets
