"""Local materials audit and deterministic, text-only document rendering."""

import json
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from tempfile import mkdtemp

from ..models.application import PreparationRequest, PreparationResponse, fingerprint
from ..models.materials import ATSReport, parse_response
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import ApplicationRepository, QueueError

HEADINGS = {
    "summary",
    "profile",
    "skills",
    "experience",
    "work experience",
    "employment",
    "education",
    "certifications",
    "projects",
    "professional development",
}


def load_materials(
    repo: ApplicationRepository, app_id: int, version: int
) -> tuple[str, PreparationResponse]:
    row = repo.db.execute(
        "SELECT fingerprint, payload FROM application_materials "
        "WHERE application_id = ? AND version = ?",
        (app_id, version),
    ).fetchone()
    if row is None:
        raise QueueError("Materials version was not found")
    response = parse_response(json.loads(row[1]))
    if fingerprint(response.model_dump(mode="json")) != row[0]:
        raise QueueError("Stored materials do not match their version fingerprint")
    return row[0], response


def save_ats(repo: ApplicationRepository, app_id: int, version: int, report: ATSReport) -> dict:
    if any(
        stamp and stamp > datetime.now(UTC)
        for stamp in (report.initial_assessed_at, report.final_assessed_at)
    ):
        raise QueueError("ATS assessment timestamp is in the future")
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        digest, response = load_materials(repo, app_id, version)
        row = db.execute(
            "SELECT payload FROM application_requests WHERE application_id = ? AND id = ?",
            (app_id, response.source_request_id),
        ).fetchone()
        request = PreparationRequest.model_validate_json(row[0]) if row else None
        if (
            not request
            or not request.vacancy.description
            or not response.cv_content
            or report.materials_fingerprint != digest
            or report.source_request_id != response.source_request_id
            or report.job_description_fingerprint != fingerprint(request.vacancy.description)
            or report.final.source_text_fingerprint != fingerprint(response.cv_content)
            or (
                isinstance(response, NativeHostedResponse)
                and report.final.source_text_fingerprint != report.final.assessed_text_fingerprint
            )
            or (
                isinstance(response, NativeHostedResponse)
                and response.native_document.final_ats_fingerprint
                != fingerprint(report.final.model_dump(mode="json"))
            )
        ):
            raise QueueError(
                "ATS result does not match the request, job description and CV version"
            )
        if report.version >= 2:
            from .hybrid_ats import validate_hybrid

            validate_hybrid(report, request, response.cv_content)
        report_fingerprint = fingerprint(report.canonical())
        inserted = db.execute(
            "INSERT OR IGNORE INTO application_ats_results VALUES (?, ?, ?, ?)",
            (app_id, version, report_fingerprint, report.model_dump_json()),
        ).rowcount
        if inserted:
            repo.event(
                app_id,
                "ats_result_imported",
                {
                    "materials_version": version,
                    "report_fingerprint": report_fingerprint,
                },
            )
    return {
        "materials_version": version,
        "inserted": bool(inserted),
        "report_fingerprint": report_fingerprint,
    }


def list_ats(repo: ApplicationRepository, app_id: int, version: int) -> list[dict]:
    load_materials(repo, app_id, version)
    return [
        {"report_fingerprint": digest, "report": ATSReport.model_validate_json(payload)}
        for digest, payload in repo.db.execute(
            "SELECT report_fingerprint, report FROM application_ats_results "
            "WHERE application_id = ? AND materials_version = ? ORDER BY rowid",
            (app_id, version),
        )
    ]


def lines(text: str, *, cv: bool):
    for i, line in enumerate(line.strip() for line in text.splitlines() if line.strip()):
        if cv and i == 0:
            yield "Title", line
        elif cv and line.casefold().rstrip(":") in HEADINGS:
            yield "Heading 1", line.rstrip(":")
        else:
            yield "Normal", line


def write_docx(path: Path, text: str, *, cv: bool) -> None:
    from docx import Document
    from docx.shared import Mm, Pt, RGBColor

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.top_margin = section.bottom_margin = Mm(17)
    section.left_margin = section.right_margin = Mm(18)
    for name, size in (("Title", 18), ("Heading 1", 11), ("Normal", 10)):
        style = doc.styles[name]
        for border in style.element.xpath("./w:pPr/w:pBdr"):
            border.getparent().remove(border)
        style.font.name, style.font.size = "Arial", Pt(size)
        style.font.color.rgb = RGBColor(0, 0, 0)
        fmt = style.paragraph_format
        fmt.space_before = Pt(8 if name == "Heading 1" else 0)
        fmt.space_after = Pt(4)
        fmt.line_spacing = 1.05
        if name in {"Title", "Heading 1"}:
            fmt.keep_with_next = True
    for style, value in lines(text, cv=cv):
        doc.add_paragraph(value, style=style)
    doc.core_properties.title = "Curriculum Vitae" if cv else "Cover Letter"
    doc.core_properties.author = ""
    doc.save(path)


def write_pdf(path: Path, text: str, *, cv: bool, invariant: bool = False) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate

    styles = {
        "Title": ParagraphStyle(
            "Title",
            fontName="Helvetica-Bold",
            fontSize=18,
            leading=22,
            spaceAfter=5,
            keepWithNext=True,
        ),
        "Heading 1": ParagraphStyle(
            "Heading",
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=13,
            spaceBefore=8,
            spaceAfter=4,
            keepWithNext=True,
        ),
        "Normal": ParagraphStyle(
            "Body",
            fontName="Helvetica",
            fontSize=10,
            leading=12,
            spaceAfter=4,
            allowWidows=False,
            allowOrphans=False,
        ),
    }
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        topMargin=17 * mm,
        bottomMargin=17 * mm,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        author="",
        title="Curriculum Vitae" if cv else "Cover Letter",
        invariant=invariant,
    )
    doc.build([Paragraph(escape(value), styles[style]) for style, value in lines(text, cv=cv)])


def render_materials(repo: ApplicationRepository, app_id: int, version: int) -> dict:
    digest, response = load_materials(repo, app_id, version)
    target = Path("data/materials") / f"application-{app_id}" / f"v{version}-{digest[:12]}"
    documents = {
        name: value
        for name, value in {
            "cv": response.cv_content,
            "cover-letter": response.cover_letter,
        }.items()
        if value
    }
    if not documents and not (response.answers or response.unknown_question_ids):
        raise QueueError("This materials version has no documents or answers")
    expected = [f"{name}.{ext}" for name in documents for ext in ("txt", "docx", "pdf")]
    if response.answers or response.unknown_question_ids:
        expected.append("application-answers.json")
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(mkdtemp(prefix=".render-", dir=target.parent))
        try:
            for name, value in documents.items():
                (stage / f"{name}.txt").write_text(value + "\n", encoding="utf-8")
                write_docx(stage / f"{name}.docx", value, cv=name == "cv")
                write_pdf(stage / f"{name}.pdf", value, cv=name == "cv")
            if "application-answers.json" in expected:
                (stage / "application-answers.json").write_text(
                    json.dumps(
                        {
                            "answers": [answer.model_dump() for answer in response.answers],
                            "unknown_question_ids": response.unknown_question_ids,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            try:
                stage.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
        except ImportError as exc:
            raise QueueError(
                "Install the local materials extra for DOCX and PDF rendering"
            ) from exc
        finally:
            if stage.exists():
                # Remove only the files this render invocation created.
                for file in stage.iterdir():
                    file.unlink()
                stage.rmdir()
    if any(not (target / name).is_file() for name in expected):
        raise QueueError("Materials output directory has an incomplete render")
    return {
        "materials_version": version,
        "fingerprint": digest,
        "files": [str((target / name).resolve()) for name in expected],
    }
