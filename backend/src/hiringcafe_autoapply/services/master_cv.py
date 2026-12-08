"""Private, source-linked candidate proposals from the master CV."""

import hashlib
import json
import re
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from sqlite3 import connect
from tempfile import NamedTemporaryFile

from ..config import Settings
from ..integrations.google_docs import read_master_cv
from ..integrations.hiringcafe import ProviderError
from ..models.candidate import CandidateBundle, validate_catalog
from ..storage.candidate_repository import PROVENANCE, CandidateRepository

SECTIONS = {
    "professional overview": "summary",
    "professional summary": "summary",
    "profile": "summary",
    "work experience": "employment",
    "employment history": "employment",
    "professional experience": "employment",
    "employment": "employment",
    "technical projects": "project",
    "projects": "project",
    "education and certifications": "education",
    "education and qualifications": "education",
    "education": "education",
    "qualifications": "education",
    "certifications": "certification",
    "skills": "skill",
    "technical skills": "skill",
    "key skills": "skill",
}
EMAIL = re.compile(r"[^@\s|]+@[^@\s|]+\.[^@\s|]+")
PHONE = re.compile(r"\+?[\d() .-]{7,}")
ISO = r"\d{4}-\d{2}-\d{2}"
CERT = re.compile(r"\b(?:certified|certification|certificate)\b", re.I)
RESULT = re.compile(
    r"^(?:achieved|delivered|built|developed|implemented|created|reduced|increased|improved|"
    r"completed|designed|automated|deployed|launched)\b",
    re.I,
)


def read_paragraphs(document: dict) -> list[dict]:
    rows = []

    def walk(nodes, tab):
        for node in nodes:
            p = node.get("paragraph", {})
            elements = [e["textRun"] for e in p.get("elements", []) if "textRun" in e]
            value = "".join(e.get("content", "") for e in elements).strip()
            if value:
                style = p.get("paragraphStyle", {})
                rows.append(
                    {
                        "text": value,
                        "locator": f"tab={tab}; index={node.get('startIndex', 0)}",
                        "bullet": "bullet" in style or "bullet" in p,
                        "links": [
                            {"locator": url, "label": e.get("content", "").strip() or None}
                            for e in elements
                            if (url := e.get("textStyle", {}).get("link", {}).get("url"))
                            and url.startswith(("https://", "http://"))
                        ],
                    }
                )
            for row in node.get("table", {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    walk(cell.get("content", []), tab)

    def walk_tabs(tabs):
        for tab in tabs:
            walk(
                tab.get("documentTab", {}).get("body", {}).get("content", []),
                tab.get("tabProperties", {}).get("tabId", "main"),
            )
            walk_tabs(tab.get("childTabs", []))

    if document.get("tabs"):
        walk_tabs(document["tabs"])
    else:
        walk(document.get("body", {}).get("content", []), "main")
    return rows


def stable_id(kind: str, *parts: str) -> str:
    key = "\x1f".join(" ".join(part.casefold().split()) for part in parts)
    return f"cv-{kind}-{hashlib.sha256(key.encode()).hexdigest()[:20]}"


def split_row(text: str) -> tuple[list[str], str | None]:
    parts = [part.strip() for part in re.split(r"[|\t]+", text) if part.strip()]
    dates = None
    if len(parts) > 1 and re.match(r"^(?:[A-Za-z]{3,9}\.?\s+)?(?:19|20)\d{2}\b", parts[-1]):
        dates = parts.pop()
    return parts, dates


def date_fields(text: str | None, *, education: bool = False) -> dict:
    if not text:
        return {}
    fields = {"date_text": text}
    pair = re.fullmatch(rf"({ISO})\s+(?:[-–—]|to)\s+({ISO}|present|current)", text, re.I)
    try:
        if pair:
            first = date.fromisoformat(pair[1])
            last = date.fromisoformat(pair[2]) if re.fullmatch(ISO, pair[2]) else None
            if last is None or last >= first:
                fields.update(started_on=first, ended_on=last)
        elif education and re.fullmatch(ISO, text):
            fields["ended_on"] = date.fromisoformat(text)
    except ValueError:
        pass
    return fields


class Proposal:
    def __init__(self, source: str, fingerprint: str, stamp: datetime):
        self.source = source
        self.fingerprint = fingerprint
        self.stamp = stamp
        self.records: dict[str, dict] = {}
        self.issues: list[dict] = []

    def flag(self, row, issue):
        self.issues.append({"locator": row["locator"], "issue": issue})

    def add(self, row, kind, key, **fields):
        if key in self.records:
            self.flag(row, "Repeated identity. Review the source before assigning another ID.")
            return None
        self.records[key] = {
            "id": key,
            "kind": kind,
            "updated_at": self.stamp,
            "verification": "self_reported",
            "source": {"kind": "google_docs", "locator": self.source},
            "references": [
                {"locator": row["locator"], "label": "Google Docs paragraph"},
                {"locator": f"sha256:{self.fingerprint}", "label": "Source content fingerprint"},
                *row["links"],
            ],
            **fields,
        }
        return key

    def profile(self, lines, overview):
        if not lines:
            return
        cells = [cell.strip() for row in lines for cell in row["text"].split("|")]
        emails = list(dict.fromkeys(m[0] for c in cells for m in EMAIL.finditer(c)))
        phones = list(
            dict.fromkeys(
                c for c in cells if PHONE.fullmatch(c) and 7 <= sum(x.isdigit() for x in c) <= 15
            )
        )
        name = lines[0]["text"]
        is_name = 2 <= len(name.split()) <= 6 and all(
            p.replace("-", "").replace("'", "").isalpha() for p in name.split()
        )
        headline = next(
            (r["text"] for r in lines[1:] if "|" in r["text"] and not EMAIL.search(r["text"])), None
        )
        self.add(
            lines[0],
            "profile",
            "profile",
            full_name=name if is_name else None,
            email=emails[0] if len(emails) == 1 else None,
            phone=phones[0] if len(phones) == 1 else None,
            professional_headline=headline,
            professional_summary="\n".join(r["text"] for r in overview) or None,
            portfolio=[link for row in lines for link in row["links"]] or None,
        )
        self.records["profile"]["references"].extend(
            {"locator": row["locator"], "label": "Google Docs profile text"}
            for row in [*lines[1:], *overview]
        )
        self.flag(lines[0], "Review contact values, location and professional summary.")

    def activities(self, lines, section):
        parent = None
        slots = Counter()
        for row in lines:
            if row["bullet"]:
                if parent is None:
                    self.flag(row, "Contribution lacks an unambiguous parent heading.")
                    continue
                kind = "achievement" if RESULT.match(row["text"]) else "responsibility"
                slots[parent, kind] += 1
                key = stable_id(kind, parent, str(slots[parent, kind]))
                self.add(row, kind, key, parent_id=parent, statement=row["text"])
                continue
            parts, dates = split_row(row["text"])
            fields = date_fields(dates)
            if section == "employment" and len(parts) == 2:
                title, employer = parts
                parent = self.add(
                    row,
                    section,
                    stable_id(section, title, employer),
                    title=title,
                    employer=employer,
                    **fields,
                )
                if not dates:
                    self.flag(row, "Employment dates unspecified for this role.")
            elif section == "project" and parts:
                name = parts[0]
                parent = self.add(
                    row,
                    section,
                    stable_id(section, name),
                    name=name,
                    description=" | ".join(parts[1:]) or None,
                    **fields,
                )
                self.flag(row, "Confirm project context and evidence before assigning proficiency.")
            else:
                parent = None
                self.flag(row, "Employment group or ambiguous role. Group dates were not assigned.")
            if dates and len(fields) == 1:
                self.flag(row, "Partial or ambiguous date preserved as written.")

    def qualifications(self, lines, section):
        for row in lines:
            parts, dates = split_row(row["text"])
            if not parts:
                continue
            if section == "certification" or CERT.search(parts[0]):
                self.add(
                    row,
                    "certification",
                    stable_id("certification", parts[0]),
                    name=parts[0],
                    issuer=parts[1] if len(parts) == 2 else None,
                    date_text=dates,
                )
                self.flag(row, "Confirm credential issuer, award date, and validity.")
            elif len(parts) == 2:
                self.add(
                    row,
                    "education",
                    stable_id("education", *parts),
                    qualification=parts[0],
                    institution=parts[1],
                    **date_fields(dates, education=True),
                )
            else:
                self.flag(row, "Qualification type or institution needs review.")
            if dates and not re.fullmatch(ISO, dates):
                self.flag(row, "Qualification date precision preserved as written.")

    def build(self, rows):
        sections = {"header": []}
        section = "header"
        for row in rows:
            label = " ".join(row["text"].casefold().strip(":").replace("&", "and").split())
            if label in SECTIONS and not row["bullet"]:
                section = SECTIONS[label]
                sections.setdefault(section, [])
            else:
                sections[section].append(row)
        if len(sections) == 1:
            raise ProviderError("Master CV has no recognised sections; review the source layout")
        self.profile(sections["header"], sections.get("summary", []))
        for kind in ("employment", "project"):
            self.activities(sections.get(kind, []), kind)
        for kind in ("education", "certification"):
            self.qualifications(sections.get(kind, []), kind)
        for row in sections.get("skill", []):
            for skill in filter(None, (p.strip() for p in re.split(r"[|\t]+", row["text"]))):
                self.add(row, "skill", stable_id("skill", skill), name=skill)
            self.flag(row, "CV skill mentions do not establish a proficiency level.")
        bundle = CandidateBundle.model_validate(
            {"version": 1, "records": list(self.records.values())}
        )
        validate_catalog({r.id: r for r in bundle.records})
        return bundle


def write_private(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(value + "\n")
        except OSError:
            tmp.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def master_source(document: dict) -> dict:
    def digest(value):
        return hashlib.sha256(
            json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()

    return {
        "document_id": document["documentId"],
        "revision": document.get("revisionId"),
        "fingerprint": digest(read_paragraphs(document)),
        "document_fingerprint": digest(
            {key: value for key, value in document.items() if key != "revisionId"}
        ),
    }


def refresh_cv(settings: Settings, *, document: dict | None = None) -> dict:
    document = read_master_cv(settings) if document is None else document
    metadata = master_source(document)
    rows = read_paragraphs(document)
    fingerprint = metadata["fingerprint"]
    source = f"https://docs.google.com/document/d/{document['documentId']}/edit"
    directory = Path("data/cv-proposals") / stable_id("source", source)
    candidate = directory / fingerprint / "candidate.json"
    review = directory / fingerprint / "review.json"
    latest = directory / "latest.json"
    previous = json.loads(latest.read_text(encoding="utf-8")) if latest.is_file() else {}
    existing = candidate.is_file() and review.is_file()
    previous_review = {}
    if existing:
        bundle = CandidateBundle.model_validate_json(candidate.read_text(encoding="utf-8"))
        previous_review = json.loads(review.read_text(encoding="utf-8"))
        flags = previous_review["flags"]
    else:
        proposal = Proposal(source, fingerprint, datetime.now(UTC))
        bundle = proposal.build(rows)
        flags = proposal.issues
    active = {}
    if settings.candidate_database_path.is_file():
        uri = settings.candidate_database_path.resolve().as_uri() + "?mode=ro"
        with closing(connect(uri, uri=True)) as conn:
            active = CandidateRepository(conn).entries()
    records = {record.id: record for record in bundle.records}
    previous_ids = set(previous.get("ids", []))
    conflicts = [
        {"id": key, "approved": active[key][2] is not None}
        for key, record in records.items()
        if key in active
        and record.model_dump(exclude=PROVENANCE) != active[key][0].model_dump(exclude=PROVENANCE)
    ]
    changed = bool(previous and previous["fingerprint"] != fingerprint)
    if changed:
        removed = sorted(previous_ids - records.keys())
        added = sorted(records.keys() - previous_ids)
        compared_fingerprint = previous["fingerprint"]
    else:
        removed = previous_review.get("missing_previous_ids", [])
        added = previous_review.get("new_ids_since_previous", [])
        compared_fingerprint = previous_review.get("compared_fingerprint")
    if not existing:
        write_private(candidate, bundle.model_dump_json(indent=2))
    write_private(
        review,
        json.dumps(
            {
                "source": source,
                "fingerprint": fingerprint,
                "flags": flags,
                "conflicts": conflicts,
                "compared_fingerprint": compared_fingerprint,
                "missing_previous_ids": removed,
                "new_ids_since_previous": added,
            },
            indent=2,
        ),
    )
    write_private(latest, json.dumps(metadata | {"ids": sorted(records)}))
    return {
        **metadata,
        "source_changed": changed,
        "generated": not existing,
        "record_counts": dict(Counter(record.kind for record in bundle.records)),
        "review_flags": len(flags),
        "conflicts": len(conflicts),
        "missing_previous_ids": len(removed),
        "proposal_path": str(candidate.resolve()),
        "review_path": str(review.resolve()),
        "review_required": True,
    }
