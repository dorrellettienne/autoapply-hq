"""Reserve hosted copies and validate their private local exports."""

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from ..models.application import Application, PreparationRequest, State
from ..models.native_cv import CopyIdentity, CopyPlanInput, NativeHostedResponse
from ..models.orchestration import OrchestrationRequest
from ..storage.application_repository import ApplicationRepository, QueueError
from .cv_policy import GITHUB_PROJECT_URL, PROJECT_LABEL, project_anchors, verify_public_repository

EXPORT_NAMES = {"docx": "cv.docx", "pdf": "cv.pdf", "txt": "cv.txt"}
LOCKED_STATES = {State.SUBMITTING, State.SUBMITTED, State.UNVERIFIED, State.CLOSED, State.WITHDRAWN}


def cv_title(name, employer, role):
    # Employment arrangement belongs in the vacancy, not the document title.
    role = re.sub(r"^\s*(?:part[\s-]*time|full[\s-]*time)\b\s*[-:|]?\s*", "", role, flags=re.I)
    role = re.sub(r"\s*\(\s*(?:part[\s-]*time|full[\s-]*time)\s*\)\s*$", "", role, flags=re.I)
    return f"{name} CV - {employer} - {role.strip()}"


def cv_pdf_filename(name, employer, role):
    title = cv_title(name, employer, role)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "-", title)
    return title.strip(" .")[:180].rstrip(" .") + ".pdf"


def get_native(repo: ApplicationRepository, app_id: int, version: int) -> dict:
    row = repo.db.execute(
        "SELECT plan, copy_started, copy, exports_directory FROM application_native_cvs "
        "WHERE application_id = ? AND materials_version = ?",
        (app_id, version),
    ).fetchone()
    if row is None:
        raise QueueError("Reserve the native document version first")
    return {
        **json.loads(row[0]),
        "copy_started": bool(row[1]),
        "copy": json.loads(row[2]) if row[2] else None,
        "exports_directory": row[3],
    }


def retire_failed_reservation(repo: ApplicationRepository, request_id: str, *, reason: str) -> None:
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM retired_native_reservations WHERE orchestration_request_id=?",
            (request_id,),
        ).fetchone():
            return
        row = db.execute(
            "SELECT payload FROM orchestration_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if not row:
            raise QueueError("Preparation request does not exist")
        request = OrchestrationRequest.model_validate_json(row[0])
        statuses = {
            status
            for (status,) in db.execute(
                "SELECT status FROM orchestration_responses WHERE request_id=?", (request_id,)
            )
        }
        if request.kind != "preparation" or "blocked" not in statuses or "completed" in statuses:
            raise QueueError("Only blocked, uncompleted preparation can be retired")
        app = repo.get(request.application_id)
        version = request.payload["expected_version"] + 1
        reservation = get_native(repo, app.id, version)
        source_id = request.payload["preparation"]["request_id"]
        if (
            (app.materials_version or 0) != version - 1
            or reservation["source_request_id"] != source_id
            or db.execute(
                "SELECT 1 FROM application_materials WHERE application_id=? AND version=?",
                (app.id, version),
            ).fetchone()
        ):
            raise QueueError("Reservation no longer matches the unregistered materials version")
        db.execute(
            "INSERT INTO retired_native_reservations VALUES (?,?,?,?,?,?,?)",
            (
                request_id,
                source_id,
                app.id,
                version,
                json.dumps(reservation),
                datetime.now(UTC).isoformat(),
                reason,
            ),
        )
        db.execute(
            "UPDATE bridge_dispatches SET status='superseded' WHERE request_id=?", (request_id,)
        )
        db.execute(
            "DELETE FROM application_native_cvs WHERE application_id=? AND materials_version=?",
            (app.id, version),
        )
        repo.event(
            app.id,
            "native_reservation_retired",
            {"request_id": request_id, "version": version, "reason": reason},
        )


def plan_native(
    repo: ApplicationRepository,
    app_id: int,
    expected_version: int,
    master_id: str | None,
    plan: CopyPlanInput,
) -> dict:
    if not master_id or plan.master_document_id != master_id:
        raise QueueError("Native preparation must use the configured protected master document")
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app = repo.get(app_id)
        if repo.db.execute(
            "SELECT 1 FROM retired_native_reservations WHERE source_request_id = ?",
            (plan.source_request_id,),
        ).fetchone():
            raise QueueError("This preparation request was superseded")
        source = db.execute(
            "SELECT payload FROM application_requests WHERE id = ? AND application_id = ?",
            (plan.source_request_id, app_id),
        ).fetchone()
        if not source:
            raise QueueError("Native preparation requires an exported request for this application")
        request = PreparationRequest.model_validate_json(source[0])
        name = next(
            (
                item.record.get("full_name")
                for item in request.evidence
                if item.record.get("kind") == "profile"
            ),
            None,
        )
        if (
            not name
            or "cv" not in request.requested_materials
            or not (request.vacancy.employer and request.vacancy.title)
        ):
            raise QueueError("Native preparation requires a named profile and a vacancy CV request")
        version = expected_version + 1
        details = plan.model_dump(mode="json") | {
            "application_id": app_id,
            "materials_version": version,
            "title": cv_title(name, request.vacancy.employer, request.vacancy.title),
        }
        previous = db.execute(
            "SELECT plan FROM application_native_cvs "
            "WHERE application_id = ? AND materials_version = ?",
            (app_id, version),
        ).fetchone()
        if previous:
            old_details = json.loads(previous[0])
            # Existing copies and frozen handoffs retain their original reservation.
            legacy_title = f"{name} CV - {request.vacancy.employer} - {request.vacancy.title}"
            if old_details.get("title") == legacy_title:
                details["title"] = legacy_title
            if old_details != details:
                raise QueueError(
                    "This materials version already has a different native preparation"
                )
        else:
            if app.state in LOCKED_STATES:
                raise QueueError("This application cannot prepare a new native CV")
            if expected_version != (app.materials_version or 0):
                raise QueueError(
                    "Materials version changed; inspect the application before reserving"
                )
            db.execute(
                "INSERT INTO application_native_cvs(application_id, materials_version, plan) "
                "VALUES (?, ?, ?)",
                (app_id, version, json.dumps(details)),
            )
    return get_native(repo, app_id, version)


def rebind_recovered_description(queue, app_id: int, version: int, new_request_id: str) -> dict:
    """Reuse an unregistered, manually prepared copy after description recovery."""
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app, job = queue._editable(app_id)
        reservation = get_native(repo, app_id, version)
        old = queue.load_request(app_id, reservation["source_request_id"])
        new = queue.load_request(app_id, new_request_id)
        if old.request_id == new.request_id:
            return reservation
        if (
            app.state in LOCKED_STATES
            or (app.materials_version or 0) != version - 1
            or app.approved_version is not None
            or not reservation["copy"]
            or reservation["exports_directory"]
            or db.execute(
                "SELECT 1 FROM application_materials WHERE application_id=? AND version=?",
                (app_id, version),
            ).fetchone()
        ):
            raise QueueError("Only an unregistered private copy can be rebound")
        if (
            (old.vacancy.description or "").strip()
            or not (new.vacancy.description or "").strip()
            or new.vacancy.description != job.description
            or old.vacancy.hiringcafe_id != new.vacancy.hiringcafe_id
            or old.vacancy.employer != new.vacancy.employer
            or old.vacancy.title != new.vacancy.title
            or old.candidate_fingerprint != new.candidate_fingerprint
            or new.candidate_fingerprint != queue.candidates.fingerprint
            or old.evidence != new.evidence
            or old.requested_materials != new.requested_materials
            or old.questions != new.questions
            or old.hosted_instructions != new.hosted_instructions
        ):
            raise QueueError(
                "Rebind requires recovered description and unchanged identity and evidence"
            )
        for (payload,) in db.execute("SELECT payload FROM orchestration_requests"):
            managed = OrchestrationRequest.model_validate_json(payload)
            if managed.kind == "preparation" and managed.payload.get("preparation", {}).get(
                "request_id"
            ) in {old.request_id, new.request_id}:
                raise QueueError("Managed preparation must use its own recovery workflow")
        plan = {
            k: v
            for k, v in reservation.items()
            if k not in {"copy_started", "copy", "exports_directory"}
        }
        plan["source_request_id"] = new.request_id
        db.execute(
            "UPDATE application_native_cvs SET plan=? "
            "WHERE application_id=? AND materials_version=?",
            (json.dumps(plan), app_id, version),
        )
        repo.event(
            app_id,
            "native_description_rebound",
            {
                "previous_reservation": reservation,
                "new_request_id": new.request_id,
                "materials_version": version,
            },
        )
    return get_native(repo, app_id, version)


def begin_copy(repo: ApplicationRepository, app_id: int, version: int) -> dict:
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        plan = get_native(repo, app_id, version)
        if not plan["copy_started"]:
            app = repo.get(app_id)
            if app.state in LOCKED_STATES or (app.materials_version or 0) != version - 1:
                raise QueueError("Application state or version changed before the hosted copy")
        allowed = db.execute(
            "UPDATE application_native_cvs SET copy_started = 1 "
            "WHERE application_id = ? AND materials_version = ? AND copy_started = 0",
            (app_id, version),
        ).rowcount
    return get_native(repo, app_id, version) | {"copy_permitted": bool(allowed)}


def bind_copy(repo: ApplicationRepository, app_id: int, version: int, copy: CopyIdentity) -> dict:
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        plan = get_native(repo, app_id, version)
        if (
            not plan["copy_started"]
            or copy.document_id == plan["master_document_id"]
            or copy.folder_id != plan["folder_id"]
            or copy.title != plan["title"]
        ):
            raise QueueError("Native copy did not match the approved reservation")
        item = copy.model_dump(mode="json")
        if plan["copy"] and plan["copy"] != item:
            raise QueueError("This materials version already has a different bound copy")
        if not plan["copy"]:
            if db.execute(
                "SELECT 1 FROM application_native_cvs WHERE document_id = ?", (copy.document_id,)
            ).fetchone():
                raise QueueError("This Google Doc is already bound to another version")
            db.execute(
                "UPDATE application_native_cvs SET document_id = ?, copy = ? "
                "WHERE application_id = ? AND materials_version = ?",
                (copy.document_id, json.dumps(item), app_id, version),
            )
    return get_native(repo, app_id, version)


def tokens(value: str) -> tuple[str, ...]:
    # Google exports use different bullet glyphs and wrap/tab whitespace.
    value = unicodedata.normalize("NFKC", value).replace("\u00ad", "")
    value = re.sub(r"[\u2010-\u2015]", "-", value)
    return tuple(re.findall(r"[^\W_]+", value.casefold()))


def validate_exports(response: NativeHostedResponse, folder: Path) -> dict[str, bytes]:
    try:
        from docx import Document
        from docx.opc.exceptions import PackageNotFoundError
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError as exc:
        raise QueueError("Install the local materials extra to verify native exports") from exc
    payloads = {}
    for ext, name in EXPORT_NAMES.items():
        content = (folder / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != response.native_document.export_fingerprints[ext]:
            raise QueueError("Native export bytes do not match the response fingerprints")
        payloads[name] = content
    try:
        text = payloads["cv.txt"].decode("utf-8-sig").strip()
    except UnicodeDecodeError as exc:
        raise QueueError("The native plain-text export must be UTF-8") from exc
    if not response.cv_content or text.replace("\r\n", "\n") != response.cv_content:
        raise QueueError("The native plain-text export differs from the validated CV")
    try:
        doc = Document(BytesIO(payloads["cv.docx"]))
        pdf_text = "\n".join(
            page.extract_text() or "" for page in PdfReader(BytesIO(payloads["cv.pdf"])).pages
        )
    except (PackageNotFoundError, BadZipFile, PdfReadError) as exc:
        raise QueueError("Unable to read an editable DOCX or selectable PDF export") from exc
    if doc.tables or doc.inline_shapes:
        raise QueueError("Review non-text structures in the native CV before registration")
    word_text = "\n".join(p.text for p in doc.paragraphs)
    if tokens(word_text) != tokens(text) or tokens(pdf_text) != tokens(text):
        raise QueueError("Native exports do not contain the same selectable CV content")
    return payloads


def verify_project_links(
    response: NativeHostedResponse,
    payloads: dict[str, bytes],
    document: dict,
    projects: dict[str, set[str]],
    *,
    required_contact_links: set[str] | None = None,
) -> int:
    from docx import Document
    from docx.text.hyperlink import Hyperlink
    from pypdf import PdfReader

    if document.get("documentId") != response.native_document.copy_identity.document_id:
        raise QueueError("Google Docs readback did not identify the bound copy")
    tabs = list(document.get("tabs", []))
    docs = []
    if not tabs:
        raise QueueError("Google Docs readback is missing the native document tabs")
    while tabs:
        tab = tabs.pop(0)
        tabs[:0] = tab.get("childTabs", [])
        for item in tab["documentTab"]["body"]["content"]:
            if "paragraph" in item:
                docs.append(
                    [
                        (run["content"], run.get("textStyle", {}).get("link", {}).get("url"))
                        for element in item["paragraph"]["elements"]
                        if (run := element.get("textRun"))
                    ]
                )
    docx = [
        [
            (item.text, item.url if isinstance(item, Hyperlink) else None)
            for item in paragraph.iter_inner_content()
        ]
        for paragraph in Document(BytesIO(payloads["cv.docx"])).paragraphs
    ]
    docs_text = "\n".join("".join(text for text, _ in paragraph) for paragraph in docs)
    if tokens(docs_text) != tokens(response.cv_content):
        raise QueueError("Google Docs readback differs from the exported CV text")
    links = project_anchors(docs, projects)
    if project_anchors(docx, projects) != links:
        raise QueueError("DOCX project hyperlinks differ from Google Docs")
    pdf = PdfReader(BytesIO(payloads["cv.pdf"]))
    pdf_links = [url for page in pdf.pages for url in pdf_project_links(page)]
    if pdf_links != links:
        raise QueueError("PDF project hyperlinks differ from Google Docs")
    if required_contact_links:
        destinations = [
            {url for paragraph in paragraphs for _, url in paragraph if url}
            for paragraphs in (docs, docx)
        ]
        destinations.append(
            {
                reference.get_object().get("/A", {}).get("/URI")
                for page in pdf.pages
                for reference in page.get("/Annots", [])
            }
        )
        if any(required_contact_links - available for available in destinations):
            raise QueueError("Candidate contact links are missing or changed in the CV")
    for url in dict.fromkeys(links):
        verify_public_repository(url)
    return len(links)


def pdf_project_links(page) -> list[str]:
    link_positions = []
    fragments = []

    def locate_link(text, matrix, text_matrix, _font, _size):
        words = text.split()
        if not words:
            return
        x, y = text_matrix[4:6]
        a, b, c, d, e, f = matrix
        # Convert the rendered text position to annotation coordinates.
        x, y = x * a + y * c + e, x * b + y * d + f
        previous = " ".join(fragment for prev_y, fragment in fragments[-4:] if abs(y - prev_y) <= 2)
        if words == ["Link"] and previous.endswith(PROJECT_LABEL.strip()):
            link_positions.append((x, y))
        fragments.append((y, " ".join(words)))

    page.extract_text(visitor_text=locate_link)
    matched = {}
    for reference in page.get("/Annots", []):
        annotation = reference.get_object()
        url = annotation.get("/A", {}).get("/URI", "")
        if GITHUB_PROJECT_URL.fullmatch(url):
            x0, y0, x1, y1 = map(float, annotation["/Rect"])
            position = next(
                (
                    index
                    for index, (x, y) in enumerate(link_positions)
                    if index not in matched and x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1
                ),
                None,
            )
            if position is None:
                raise QueueError("PDF repository hyperlink must cover the visible Link text")
            matched[position] = url
    return [matched[index] for index in sorted(matched)]


def record_native(
    repo: ApplicationRepository,
    app: Application,
    response: NativeHostedResponse,
    payloads: dict[str, bytes],
) -> None:
    plan = get_native(repo, app.id, app.materials_version)
    native = response.native_document
    if (
        plan["copy"] != native.copy_identity.model_dump(mode="json")
        or plan["source_request_id"] != response.source_request_id
        or plan["master_document_id"] != native.master_document_id
        or plan["master_revision"] != native.master_revision
        or plan["source_fingerprint"] != native.source_fingerprint
    ):
        raise QueueError("Native response differs from its protected master or copy reservation")
    target = Path("data/materials") / f"application-{app.id}" / f"native-v{app.materials_version}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        with TemporaryDirectory(dir=target.parent, prefix=".native-") as tmp:
            stage = Path(tmp) / "exports"
            stage.mkdir()
            for name, payload in payloads.items():
                (stage / name).write_bytes(payload)
            stage.rename(target)
    if any((target / name).read_bytes() != content for name, content in payloads.items()):
        raise QueueError("Stored native exports differ from the registered version")
    if not plan["exports_directory"]:
        repo.db.execute(
            "UPDATE application_native_cvs SET exports_directory = ? "
            "WHERE application_id = ? AND materials_version = ?",
            (str(target), app.id, app.materials_version),
        )


def native_exports(
    repo: ApplicationRepository, app_id: int, version: int, response: NativeHostedResponse
) -> dict:
    plan = get_native(repo, app_id, version)
    if not plan["exports_directory"]:
        raise QueueError("Native exports have not been registered")
    target = Path(plan["exports_directory"])
    validate_exports(response, target)
    return {
        "materials_version": version,
        "document_url": response.native_document.copy_identity.document_url,
        "files": [str((target / name).resolve()) for name in EXPORT_NAMES.values()],
    }


def register_native_materials(settings, queue, app_id, expected_version, response, folder):
    from ..integrations.google_docs import read_document
    from ..models.application import fingerprint
    from .cv_policy import validate_materials_policy

    payloads = validate_exports(response, folder)
    if queue.repo.get(app_id).materials_fingerprint != fingerprint(
        response.model_dump(mode="json")
    ):
        request = queue.load_request(app_id, response.source_request_id)
        projects = validate_materials_policy(response, request)
        document = read_document(settings, response.native_document.copy_identity.document_id)
        verify_project_links(response, payloads, document, projects)
    return queue.register_materials(
        app_id,
        expected_version,
        response,
        persist_native=lambda app: record_native(queue.repo, app, response, payloads),
    )
