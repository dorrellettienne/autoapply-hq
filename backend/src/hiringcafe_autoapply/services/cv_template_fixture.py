"""Live synthetic native edit fixture. Never touches a candidate CV."""

from io import BytesIO

from docx import Document
from docx.text.hyperlink import Hyperlink
from pypdf import PdfReader

from ..integrations.google_bridge import DOC, DOCS
from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .master_cv import read_paragraphs
from .native_cv import pdf_project_links, tokens
from .worker_native_edit import assert_readback, batch_requests, proposed, utf16

NAME = "AutoApply Synthetic CV Template Test"
KEY = fingerprint(["synthetic-cv-template-test", 1])
REPO = "https://github.com/example/synthetic-fixture"
ORIGINAL = [
    "Synthetic Candidate",
    "Example technology candidate",
    "Synthetic contact",
    "PROFESSIONAL OVERVIEW",
    "Synthetic overview for a test.",
    "WORK EXPERIENCE",
    "CENTRAL ADMINISTRATION & ADMISSIONS ASSISTANT | Example Employer",
    "Synthetic responsibility seven.",
    "Synthetic responsibility eight.",
    "Synthetic responsibility nine.",
    "Synthetic responsibility ten.",
    "Synthetic responsibility eleven.",
    "EARLIER CUSTOMER FACING EXPERIENCE",
    "Synthetic earlier employer A",
    "Synthetic earlier employer B",
    "Synthetic earlier employer C",
    "TECHNICAL PROJECTS",
    "Booking Engine | Example project | GitHub Project Link",
    "Synthetic project bullet A.",
    "Synthetic project bullet B.",
    "Synthetic project bullet C.",
    "EDUCATION & CERTIFICATIONS",
    "Example Degree",
    "Example Certification",
    "SKILLS",
    "Skill A\tSkill B\tSkill C",
    "Skill D\tSkill E\tSkill F",
    "Skill G\tSkill H\tSkill I",
]
BULLETS = (7, 8, 9, 10, 11, 18, 19, 20)


def run(client):
    client.check()
    identifier = client.find_operation(KEY)
    if not identifier:
        identifier = client.create_document(KEY, NAME)
    if identifier in client.forbidden:
        raise QueueError("Synthetic fixture is protected")
    if client.private(identifier, DOC, in_folder=True).get("name") != NAME:
        raise QueueError("Synthetic fixture identity changed")
    doc = client.document(identifier)
    rows = read_paragraphs(doc)
    if rows:
        # A prior live test remains intact; never overwrite an ambiguous fixture.
        raise QueueError("Synthetic template fixture already exists; use recorded receipt")
    tab = doc["tabs"][0]["tabProperties"]["tabId"]
    ranges = []
    start = 1
    for text in ORIGINAL:
        end = start + utf16(text)
        ranges.append((start, end))
        start = end + 1
    project_start, project_end = ranges[17]
    _ = project_start
    requests = [
        {"insertText": {"location": {"index": 1, "tabId": tab}, "text": "\n".join(ORIGINAL)}}
    ]
    for i in BULLETS:
        a, b = ranges[i]
        requests.append(
            {
                "createParagraphBullets": {
                    "range": {"startIndex": a, "endIndex": b, "tabId": tab},
                    "bulletPreset": "BULLET_DISC_CIRCLE_SQUARE",
                }
            }
        )
    requests.append(
        {
            "updateTextStyle": {
                "range": {
                    "startIndex": project_end - utf16("GitHub Project Link"),
                    "endIndex": project_end,
                    "tabId": tab,
                },
                "textStyle": {"link": {"url": REPO}},
                "fields": "link",
            }
        }
    )
    client.call(
        "POST",
        f"{DOCS}/{identifier}:batchUpdate",
        json={
            "writeControl": {"requiredRevisionId": doc["revisionId"]},
            "requests": requests,
        },
    )
    initial = client.document(identifier)
    rows = read_paragraphs(initial)
    if [r["text"] for r in rows] != ORIGINAL:
        raise QueueError("Synthetic fixture initial readback differs")
    draft = {
        "copy_revision": initial["revisionId"],
        "edits": [
            {"index": 1, "text": "Synthetic support candidate", "evidence_ids": ["fixture"]},
            {
                "index": 4,
                "text": "Synthetic revised overview for a longer private test.",
                "evidence_ids": ["fixture"],
            },
            {"index": 7, "text": "Synthetic revised responsibility.", "evidence_ids": ["fixture"]},
            {"index": 25, "text": "Skill J\tSkill K\tSkill L", "evidence_ids": ["fixture"]},
        ],
    }
    edits, expected, repo = proposed(rows, draft, {"fixture"})
    requests = batch_requests(initial, rows, edits, repo)
    result = client.call(
        "POST",
        f"{DOCS}/{identifier}:batchUpdate",
        json={
            "writeControl": {"requiredRevisionId": initial["revisionId"]},
            "requests": requests,
        },
    )
    replies = result.get("replies", [])
    if len(replies) != len(requests) or any(
        x.get("replaceAllText", {}).get("occurrencesChanged") != 1 for x in replies[: len(edits)]
    ):
        raise QueueError("Synthetic replacement counts differ")
    final = client.document(identifier)
    assert_readback(rows, read_paragraphs(final), expected, repo)
    exports = client.capture_native_exports(identifier, final["revisionId"])
    word = Document(BytesIO(exports["docx"]))
    pdf = PdfReader(BytesIO(exports["pdf"]))
    txt = exports["txt"].decode("utf-8-sig")
    if len(pdf.pages) != 1 or any(
        tokens(v) != tokens(txt)
        for v in (
            "\n".join(p.text for p in word.paragraphs),
            "\n".join(p.extract_text() or "" for p in pdf.pages),
        )
    ):
        raise QueueError("Synthetic fixture export content or page count differs")
    word_links = [
        (r.text, r.url)
        for p in word.paragraphs
        for r in p.iter_inner_content()
        if isinstance(r, Hyperlink)
    ]
    pdf_links = [v for p in pdf.pages for v in pdf_project_links(p)]
    if word_links != [("Link", REPO)] or pdf_links != [REPO]:
        raise QueueError("Synthetic fixture project anchors differ in exports")
    return {
        "status": "synthetic_cv_template_verified",
        "document_id": identifier,
        "paragraphs": len(expected),
        "edits": len(edits),
        "pages": 1,
        "exports": {ext: len(blob) for ext, blob in exports.items()},
    }
