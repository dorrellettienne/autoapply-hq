"""Read-only history sources and conservative vacancy reconciliation."""

import json
import re
import unicodedata
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from pydantic import AwareDatetime, Field, HttpUrl, field_validator

from ..models.application import Contract, State, Text, fingerprint
from ..storage.application_repository import QueueError

HEADERS = (
    "Employer",
    "Role",
    "Requisition ID",
    "Application URL",
    "Location / work mode",
    "Salary",
    "Fit and gaps",
    "Materials URL",
    "Status",
    "Last updated (UK)",
    "Submitted (UK)",
    "Submission route",
    "Confirmation / evidence",
)
POSITIVE = {"submitted", "acknowledged", "assessment", "interview", "rejected", "withdrawn"}
REVIEW = {"probable_previous_application", "conflicting_records", "manual_review_required"}
BLOCKING = REVIEW | {"confirmed_previous_application"}
EvidenceStatus = Literal[
    "submitted",
    "acknowledged",
    "assessment",
    "interview",
    "rejected",
    "withdrawn",
    "prepared",
    "not_submitted",
    "unverified",
    "unknown",
]


def normalized(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value or "").casefold()))


def canonical_url(value):
    if not value:
        return None
    url = urlsplit(str(value))
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or "@" in unquote(url.path)
    ):
        return None
    query = sorted(
        (key, val)
        for key, val in parse_qsl(url.query)
        if key.casefold() in {"id", "jobid", "job_id", "job", "gh_jid", "requisitionid", "reqid"}
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", val)
    )
    if not query and url.path.rstrip("/").casefold().rsplit("/", 1)[-1] in {
        "",
        "jobs",
        "careers",
        "apply",
        "search",
        "openings",
        "vacancies",
    }:
        return None
    return urlunsplit(("https", url.netloc.casefold(), url.path.rstrip("/"), urlencode(query), ""))


class Evidence(Contract):
    locator: Text
    employer: Text
    role: Text
    status: EvidenceStatus
    requisition_id: Text | None = None
    requisition_verified: bool = False
    application_url: HttpUrl | None = None
    hiringcafe_id: Text | None = None
    location: Text | None = None
    submitted_on: date | None = None
    occurred_on: date | None = None
    message_at: AwareDatetime | None = None

    @field_validator("employer", "role", "requisition_id", "hiringcafe_id", "location")
    @classmethod
    def concise_metadata(cls, value):
        if value and (len(value) > 240 or re.search(r"[\r\n@]|https?://", value, re.I)):
            raise ValueError("Expected concise application metadata")
        return value

    @field_validator("application_url", mode="before")
    @classmethod
    def remove_tracking(cls, value):
        return canonical_url(value)


class GmailHistory(Contract):
    version: Literal[1]
    source: Literal["gmail"]
    coverage: Literal["targeted", "sample", "unavailable"]
    records: list[Evidence] = Field(max_length=2000)

    @field_validator("records")
    @classmethod
    def safe_metadata(cls, values):
        locators = [item.locator for item in values]
        if len(locators) != len(set(locators)) or any(
            not re.fullmatch(r"[0-9a-f]{8,32}", item) for item in locators
        ):
            raise ValueError("Gmail requires unique opaque message IDs")
        if any(record.status not in POSITIVE or record.message_at is None for record in values):
            raise ValueError("Gmail requires a dated application event")
        return values

    @field_validator("records")
    @classmethod
    def reject_unavailable_records(cls, values, info):
        if info.data.get("coverage") == "unavailable" and values:
            raise ValueError("Unavailable Gmail coverage cannot contain records")
        return values


class TrackerUpdate(Contract):
    version: Literal[1] = 1
    application_id: int
    hiringcafe_id: Text
    employer: Text
    role: Text
    requisition_id: Text | None = None
    application_url: HttpUrl | None = None
    materials_version: int | None = None
    materials_url: HttpUrl | None = None
    submitted_at: AwareDatetime | None = None
    submission_route: Text | None = None
    confirmation_reference: Text | None = None
    status: Literal[
        "materials_prepared",
        "ready_for_review",
        "approved",
        "submitted",
        "submission_unverified",
        "failed",
        "withdrawn",
        "employer_response_received",
        "not_submitted",
    ]
    recorded_at: AwareDatetime
    status_fingerprint: Text


def row_date(value):
    value = str(value or "").strip()
    for format_ in (
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d/%m/%y",
        "%d %b %Y",
        "%d %B %Y",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(value, format_).date()
        except ValueError:
            continue
    return None


def row_status(value):
    value = normalized(value)
    return {
        "applied": "submitted",
        "submitted": "submitted",
        "application sent": "submitted",
        "acknowledged": "acknowledged",
        "application received": "acknowledged",
        "employer response received": "acknowledged",
        "assessment": "assessment",
        "interview": "interview",
        "interviewing": "interview",
        "rejected": "rejected",
        "unsuccessful": "rejected",
        "withdrawn": "withdrawn",
        "offer": "interview",
        "materials prepared": "prepared",
        "ready for review": "prepared",
        "approved": "prepared",
        "not applied": "not_submitted",
        "not submitted": "not_submitted",
        "submission unverified": "unverified",
    }.get(value, "unknown")


def parse_tracker(rows):
    if not rows or tuple(str(cell).strip() for cell in rows[0]) != HEADERS:
        raise QueueError("Applications tab headers differ from the expected 13-column schema")
    records = []
    skipped = 0
    for index, row in enumerate(rows[1:], 2):
        fields = [str(value).strip() if value is not None else "" for value in row]
        if not any(fields):
            continue
        fields += [""] * (len(HEADERS) - len(fields))
        if not fields[0] or not fields[1]:
            skipped += 1
            continue
        status = row_status(fields[8])
        submitted = row_date(fields[10])
        if submitted and status in {"unknown", "prepared"}:
            status = "submitted" if status == "unknown" else "unverified"
        records.append(
            Evidence(
                locator=f"Applications!A{index}:M{index}",
                employer=fields[0],
                role=fields[1],
                requisition_id=fields[2] or None,
                application_url=fields[3] or None,
                location=fields[4] or None,
                status=status,
                submitted_on=submitted,
                occurred_on=row_date(fields[9]),
            )
        )
    return records, skipped


def parse_masterlist(rows):
    expected = ("Role", "Company", "Location", "Date applied", "Status", "Job Link")
    header = rows[0] if rows else []
    if any(header.count(label) != 1 for label in expected):
        raise QueueError("Historical masterlist is missing its application columns")
    indexes = [header.index(label) for label in expected]
    records = []
    skipped = 0
    for index, row in enumerate(rows[1:], 2):
        if not any(row):
            continue
        title, employer, location, applied, status, url = (
            str(row[col] or "").strip() if col < len(row) else "" for col in indexes
        )
        if not title or not employer:
            skipped += 1
            continue
        records.append(
            Evidence(
                locator=f"Job Application Masterlist!{index}:{index}",
                employer=employer,
                role=title,
                location=location or None,
                submitted_on=row_date(applied),
                application_url=url or None,
                status="withdrawn"
                if normalized(status) == "offer declined"
                else row_status(status),
            )
        )
    return records, skipped


def parse_hiringcafe_history(rows):
    expected = [
        "Added At",
        "Company",
        "Job Title",
        "Location",
        "Salary",
        "Status",
        "Source",
        "Job URL",
    ]
    if not rows or rows[0][: len(expected)] != expected:
        raise QueueError("Historical Hiring Cafe Imports tab has unexpected headers")
    records = []
    skipped = 0
    for index, row in enumerate(rows[1:], 2):
        if not any(row):
            continue
        if len(row) < 8 or not row[1] or not row[2] or row_status(row[5]) not in POSITIVE:
            skipped += 1
            continue
        records.append(
            Evidence(
                locator=f"Hiring Cafe Imports!{index}:{index}",
                employer=str(row[1]),
                role=str(row[2]),
                location=str(row[3]) if row[3] else None,
                application_url=row[7] or None,
                status=row_status(row[5]),
                occurred_on=row_date(row[0]),
            )
        )
    return records, skipped


def import_evidence(repo, source, records, *, coverage="targeted", immutable=False):
    payload = {item.locator: item.model_dump(mode="json") for item in records}
    if len(payload) != len(records):
        raise QueueError("History import contains duplicate evidence locators")
    receipt = fingerprint({"source": source, "coverage": coverage, "records": payload})
    now = datetime.now(UTC).isoformat()
    inserted = unchanged = revised = conflicts = 0
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        for locator, record in payload.items():
            digest = fingerprint(record)
            latest = db.execute(
                "SELECT fingerprint FROM history_evidence WHERE source=? AND locator=? "
                "ORDER BY id DESC LIMIT 1",
                (source, locator),
            ).fetchone()
            if latest and latest[0] == digest:
                unchanged += 1
                continue
            if latest and immutable:
                conflicts += 1
                continue
            db.execute(
                "INSERT INTO history_evidence(source,locator,fingerprint,imported_at,payload) "
                "VALUES (?,?,?,?,?)",
                (source, locator, digest, now, json.dumps(record)),
            )
            if latest:
                revised += 1
            else:
                inserted += 1
        db.execute(
            "INSERT OR IGNORE INTO history_imports VALUES (?,?,?,?)",
            (receipt, source, now, coverage),
        )
    result = {"source": source, "inserted": inserted, "revised": revised, "unchanged": unchanged}
    return result | {"conflicts": conflicts} if immutable else result


def evidence_rows(repo):
    scope = (
        "AND hq_employer_allowed(json_extract(payload,'$.employer')) "
        if repo.employer_scope
        else ""
    )
    return repo.db.execute(
        "SELECT source, fingerprint, payload, imported_at FROM history_evidence AS evidence WHERE "
        "id=(SELECT max(id) FROM history_evidence WHERE source=evidence.source "
        f"AND locator=evidence.locator) {scope}ORDER BY source, locator"
    )


@lru_cache(maxsize=2048)
def parsed_history_record(raw):
    item = Evidence.model_validate_json(raw)
    return (
        item,
        normalized(item.employer),
        normalized(item.role),
        canonical_url(item.application_url),
        (item.requisition_id or "").casefold().strip(),
    )


def prepared_evidence(repo):
    """Read fresh evidence rows; reuse parsing only for identical immutable payloads."""
    return [
        (source, digest, item, imported_at, employer, role, url, req)
        for source, digest, raw, imported_at in evidence_rows(repo)
        for item, employer, role, url, req in [parsed_history_record(raw)]
    ]


def correction_masks(repo, app_id):
    """Supersede only the exact evidence and attempts reviewed by the candidate."""
    evidence, attempts = set(), set()
    for (raw,) in repo.db.execute(
        "SELECT detail FROM application_events WHERE application_id=? "
        "AND action='application_marked_not_applied'", (app_id,),
    ):
        record = json.loads(raw)
        evidence.update((item["source"], item["fingerprint"]) for item in record["evidence"])
        attempts.update(record["attempt_ids"])
    return evidence, attempts


def findings(repo, job, aliases=(), *, ignored=()):
    if job is None:
        return {"outcome": "history_unavailable", "confidence": "none", "evidence": []}
    matches = []
    requisition = (job.employer_requisition_id or "").casefold().strip()
    url = canonical_url(job.canonical_application_url or job.application_url)
    records = getattr(repo, "_history_view_evidence", None)
    if records is None:
        records = prepared_evidence(repo)
    employer_key, role_key = normalized(job.employer), normalized(job.title)
    board_url = canonical_url(job.hiringcafe_url)
    ids = {job.hiringcafe_id, *aliases}
    for source, digest, item, imported_at, employer_name, role, evidence_url, item_req in records:
        if (source, digest) in ignored:
            continue
        employer = employer_name == employer_key
        title = role == role_key
        same_id = bool(item.hiringcafe_id and item.hiringcafe_id in ids)
        same_id = same_id or bool(evidence_url and evidence_url == board_url)
        same_url = bool(url and url == evidence_url)
        same_req = bool(employer and requisition and requisition == item_req)
        different_req = bool(requisition and item_req and requisition != item_req)
        exact = (
            same_id
            or same_url
            or (same_req and job.requisition_verified and item.requisition_verified)
        )
        if different_req and not exact:
            continue
        if not exact and not (employer and title):
            continue
        location_conflict = (
            item.location
            and job.location
            and not (
                normalized(item.location) in normalized(job.location)
                or normalized(job.location) in normalized(item.location)
            )
        )
        posted = job.posted_at.date() if isinstance(job.posted_at, datetime) else job.posted_at
        date_conflict = bool(posted and item.submitted_on and item.submitted_on < posted)
        confidence = "exact" if exact else "probable"
        rationale = (
            "hiringcafe_id"
            if same_id
            else "application_url"
            if same_url
            else "verified_requisition"
            if exact
            else "employer_and_title"
        )
        conflict = bool(exact and (different_req or not employer or date_conflict))
        if not exact and (location_conflict or date_conflict):
            confidence = "review"
            rationale += "_location_or_date_differs"
        matches.append(
            {
                "source": source,
                "locator": item.locator,
                "fingerprint": digest,
                "imported_at": imported_at,
                "status": item.status,
                "confidence": confidence,
                "rationale": rationale,
                "conflict": conflict,
                "submitted_on": item.submitted_on.isoformat() if item.submitted_on else None,
            }
        )
    exact_positive = any(m["confidence"] == "exact" and m["status"] in POSITIVE for m in matches)
    exact_negative = any(
        m["confidence"] == "exact" and m["status"] == "not_submitted" for m in matches
    )
    if any(m["conflict"] for m in matches) or exact_positive and exact_negative:
        outcome, confidence = "conflicting_records", "review"
    elif exact_positive:
        outcome, confidence = "confirmed_previous_application", "exact"
    elif any(m["confidence"] == "probable" and m["status"] in POSITIVE for m in matches):
        outcome, confidence = "probable_previous_application", "probable"
    elif any(m["status"] in POSITIVE | {"unverified", "unknown"} for m in matches):
        outcome, confidence = "manual_review_required", "review"
    elif repo.db.execute(
        "SELECT 1 FROM history_imports WHERE coverage <> 'unavailable' LIMIT 1"
    ).fetchone():
        outcome, confidence = "no_matching_record", "none"
    else:
        outcome, confidence = "history_unavailable", "none"
    return {"outcome": outcome, "confidence": confidence, "evidence": matches}


def effective_history(repo, app, job):
    aliases = [
        value
        for (value,) in repo.db.execute(
            "SELECT value FROM application_keys WHERE kind='hiringcafe' AND application_id=?",
            (app.id,),
        )
    ]
    ignored, _ = correction_masks(repo, app.id)
    result = findings(repo, job, aliases, ignored=ignored)
    if app.history_status in {"previously_submitted", "submission_unverified"}:
        match = {
            "source": "local_application_history",
            "locator": app.history_reference,
            "status": app.history_status,
            "confidence": "exact",
            "rationale": "existing_submission_evidence",
        }
        result["evidence"].append(match)
        if (
            app.history_status == "previously_submitted"
            and result["outcome"] != "conflicting_records"
        ):
            result.update(outcome="confirmed_previous_application", confidence="exact")
        elif result["outcome"] not in BLOCKING:
            result.update(outcome="manual_review_required", confidence="review")
    digest = fingerprint(result)
    resolved = repo.db.execute(
        "SELECT reference FROM history_resolutions WHERE application_id=? AND fingerprint=?",
        (app.id, digest),
    ).fetchone()
    return result | {"fingerprint": digest, "manual_resolution": resolved[0] if resolved else None}



def submission_status(repo, app, history):
    """One evidence-based submission outcome for Site, dashboard and exports."""
    _, corrected = correction_masks(repo, app.id)
    confirmed = any(row[0] not in corrected for row in repo.db.execute(
        "SELECT id FROM submission_attempts WHERE application_id=? AND state='confirmed_submitted'",
        (app.id,),
    ))
    if confirmed or history["outcome"] == "confirmed_previous_application":
        return "confirmed"
    if app.state in {"submission_in_progress", "submission_unverified", "submitted"} or (
        app.history_status == "submission_unverified"
    ):
        return "uncertain"
    return "none"


def mark_not_applied(queue, app_id, reason, *, validate=None):
    """Audited candidate correction; retain evidence and require fresh approval."""
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        raise QueueError("Explain why this application was incorrectly marked as applied")
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app = repo.get(app_id)
        job = queue.view(app)["vacancy"]
        from .hq_scope import employer_allowed

        if not job or not employer_allowed(job.employer):
            raise QueueError("This application is protected or unavailable")
        if validate:
            validate()
        if db.execute(
            "SELECT 1 FROM submission_attempts WHERE application_id=? "
            "AND state IN ('submission_in_progress','submission_unverified')", (app_id,),
        ).fetchone() or app.state in {State.SUBMITTING, State.UNVERIFIED}:
            raise QueueError("Resolve the active or uncertain submission attempt first")
        history = effective_history(repo, app, job)
        if submission_status(repo, app, history) != "confirmed":
            raise QueueError("This application is no longer recorded as applied; refresh")
        attempt_ids = [row[0] for row in db.execute(
            "SELECT id FROM submission_attempts WHERE application_id=? "
            "AND state='confirmed_submitted'", (app_id,),
        )]
        evidence = [
            {"source": item["source"], "fingerprint": item["fingerprint"]}
            for item in history["evidence"] if item.get("fingerprint")
        ]
        prior_attempts = [dict(zip(
            ("id", "state", "approval_id", "created_at", "action_at", "evidence"), row,
            strict=True,
        )) for row in db.execute(
            "SELECT id,state,approval_id,created_at,action_at,evidence FROM submission_attempts "
            "WHERE application_id=? AND state='confirmed_submitted'", (app_id,),
        )]
        repo.event(app_id, "application_marked_not_applied", {
            "reason": reason.strip(), "prior_record": app.model_dump(mode="json"),
            "history_fingerprint": history["fingerprint"], "evidence": evidence,
            "attempt_ids": attempt_ids,
            "prior_attempts": prior_attempts,
        })
        db.execute(
            "UPDATE submission_attempts SET state='corrected_not_submitted' "
            "WHERE application_id=? AND state='confirmed_submitted'", (app_id,),
        )
        db.execute(
            "UPDATE submission_approvals SET invalidated_at=? WHERE application_id=? "
            "AND invalidated_at IS NULL", (datetime.now(UTC).isoformat(), app_id),
        )
        state = app.state if app.state in {State.CLOSED, State.WITHDRAWN} else (
            State.CLOSED if job.availability == "closed" else (
                State.MATERIALS_READY if app.materials_version else State.NEEDS_INPUT
            )
        )
        repo.save(app.model_copy(update={
            "state": state, "history_status": "clear",
            "history_reference": "Candidate corrected mistaken Applied record: " + reason.strip(),
            "approved_version": None, "approved_fingerprint": None,
        }))
    return "Marked as not applied. Original records retained; fresh review and approval required."


def history_blocks(repo, app, job):
    result = effective_history(repo, app, job)
    return result["outcome"] in BLOCKING and not result["manual_resolution"]


def reconcile_history(queue, app_id, *, persist=False):
    repo = queue.repo
    app = repo.get(app_id)
    try:
        job, _ = queue.vacancies.resolve(app.hiringcafe_id)
    except QueueError:
        job = None
    result = effective_history(repo, app, job)
    if persist:
        with repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            result = effective_history(repo, app, job)
            latest = db.execute(
                "SELECT fingerprint FROM history_reconciliations WHERE application_id=? "
                "ORDER BY id DESC LIMIT 1",
                (app.id,),
            ).fetchone()
            revision = fingerprint(result)
            if not latest or latest[0] != revision:
                db.execute(
                    "INSERT INTO history_reconciliations VALUES (NULL,?,?,?,?)",
                    (
                        app.id,
                        revision,
                        datetime.now(UTC).isoformat(),
                        json.dumps(result),
                    ),
                )
                repo.event(
                    app.id,
                    "history_matches_evaluated",
                    {
                        "outcome": result["outcome"],
                        "fingerprint": result["fingerprint"],
                    },
                )
    return {
        "application_id": app.id,
        "employer": job.employer if job else None,
        "role": job.title if job else None,
        "history_status": app.history_status,
    } | result


def resolve_history(queue, app_id, reference):
    if not reference.strip():
        raise QueueError("Provide a candidate-authorised resolution reference")
    with queue.repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        result = reconcile_history(queue, app_id)
        if result["outcome"] not in REVIEW or result["history_status"] in {
            "previously_submitted",
            "submission_unverified",
        }:
            raise QueueError(
                "Only ambiguous matches without existing submission evidence can be cleared"
            )
        db.execute(
            "INSERT OR IGNORE INTO history_resolutions VALUES (?,?,?,?)",
            (
                app_id,
                result["fingerprint"],
                reference,
                datetime.now(UTC).isoformat(),
            ),
        )
    return reconcile_history(queue, app_id, persist=True)


OUTBOUND = {
    "materials_ready": "materials_prepared",
    "ready_for_review": "ready_for_review",
    "approved": "approved",
    "submitted": "submitted",
    "submission_unverified": "submission_unverified",
    "failed": "failed",
    "withdrawn": "withdrawn",
}


def export_tracker_update(queue, app, *, employer_response=False):
    job, _ = queue.vacancies.resolve(app.hiringcafe_id)
    events = queue.repo.history(app.id)
    history = effective_history(queue.repo, app, job)
    submission = submission_status(queue.repo, app, history)
    if employer_response:
        result = queue.repo.db.execute(
            "SELECT payload,checked_at FROM history_reconciliations WHERE application_id=? "
            "ORDER BY id DESC LIMIT 1",
            (app.id,),
        ).fetchone()
        current = effective_history(queue.repo, app, job)
        if (
            not result
            or json.loads(result[0])["fingerprint"] != current["fingerprint"]
            or not any(
                match["confidence"] == "exact"
                and match["status"] in {"acknowledged", "assessment", "interview", "rejected"}
                for match in json.loads(result[0])["evidence"]
            )
        ):
            raise QueueError("An exact employer response is required")
        status, timestamp = "employer_response_received", result[1]
    else:
        status = (
            "submitted" if submission == "confirmed"
            else "submission_unverified" if submission == "uncertain"
            else OUTBOUND.get(app.state)
        )
        if not status and app.materials_version:
            status = "materials_prepared"
        if not status and queue.repo.db.execute(
            "SELECT 1 FROM application_events WHERE application_id=? "
            "AND action='application_marked_not_applied'", (app.id,),
        ).fetchone():
            status = "not_submitted"
        if not status:
            raise QueueError("This application state has no outbound tracker status")
        timestamp = next(
            (
                event["recorded_at"]
                for event in reversed(events)
                if event["action"] == "history_reconciled" and submission != "none"
                or event["action"] == "transition"
                or event["action"] == "materials_registered"
                and status == "materials_prepared"
            ),
            events[0]["recorded_at"],
        )
    body = {
        "version": 1,
        "application_id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "employer": job.employer,
        "role": job.title,
        "requisition_id": job.employer_requisition_id if job.requisition_verified else None,
        "application_url": canonical_url(job.canonical_application_url or job.application_url),
        "materials_version": app.materials_version,
        "status": status,
        "recorded_at": timestamp,
    }
    if status == "submitted":
        _, corrected = correction_masks(queue.repo, app.id)
        confirmed = next((row[:3] for row in queue.repo.db.execute(
            "SELECT attempt.action_at,attempt.evidence,approval.snapshot,attempt.id "
            "FROM submission_attempts AS attempt "
            "JOIN submission_approvals AS approval ON approval.id=attempt.approval_id "
            "WHERE attempt.application_id=? AND attempt.state='confirmed_submitted'",
            (app.id,),
        ) if row[3] not in corrected), None)
        if confirmed:
            action_at, raw_evidence, raw_snapshot = confirmed
            evidence = json.loads(raw_evidence)
            snapshot = json.loads(raw_snapshot)
            body.update(
                application_url=snapshot["destination"],
                materials_url=snapshot["materials_url"],
                submitted_at=action_at,
                submission_route=snapshot["platform"],
                confirmation_reference=evidence["reference"],
            )
        elif history["outcome"] == "confirmed_previous_application":
            # Candidate history is evidence, not an automated attempt or known submit time.
            body["confirmation_reference"] = app.history_reference or next(
                (str(item["locator"]) for item in history["evidence"]
                 if item["confidence"] == "exact" and not item.get("conflict")),
                None,
            )
    return TrackerUpdate(**body, status_fingerprint=fingerprint(body))
