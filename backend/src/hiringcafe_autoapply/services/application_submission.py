"""Version-bound application review, approval and durable execution attempts."""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, Field, ValidationError

from ..models.application import Contract, State, Text, fingerprint
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import QueueError
from .application_browser import latest_observation, map_disclosures
from .materials import load_materials
from .native_cv import cv_pdf_filename, native_exports
from .quality import PASSING, quality_status

ACTIVE = {"submission_in_progress", "submission_unverified", "confirmed_submitted"}
STATES = {
    "confirmed_submitted": State.SUBMITTED,
    "submission_unverified": State.UNVERIFIED,
    "confirmed_failure": State.FAILED,
}
SPECIAL = {"location_fit", "suitability_exception"}
REUSABLE = {
    "citizenship": "other",
    "uk_work_authorisation": "work_authorisation",
    "uk_visa_sponsorship_required": "sponsorship",
    "uk_remote_employment_eligible": "work_authorisation",
    "accepted_work_arrangements": "remote_preferences",
    "base_location": "location",
    "address_line_1": "location",
    "address_town_city": "location",
    "address_postcode": "location",
    "notice_period": "notice_period",
}


def normalise_label(value):
    return " ".join(re.findall(r"\w+", (value or "").casefold()))


def recurring_fact(recorded, key):
    item = recorded.get(key)
    if item and item.get("scope") == "recurring" and item.get("category") == REUSABLE[key]:
        return item
    return None


def saved_location_fit(job, recorded):
    """Derive only the exact standing location preference, never an approval."""
    if job is None or "location_fit" in recorded:
        return None
    base = recurring_fact(recorded, "base_location")
    arrangements = recurring_fact(recorded, "accepted_work_arrangements")
    if not base or not arrangements:
        return None
    if normalise_label(base["value"]) not in {"london uk", "london united kingdom"}:
        return None
    if normalise_label(arrangements["value"]) != "london hybrid and uk remote":
        return None
    location = normalise_label(job.location)
    arrangement = normalise_label(job.working_arrangement)
    london = {
        "london",
        "london uk",
        "london england",
        "london england united kingdom",
        "london united kingdom",
        "london england uk",
    }
    uk = {"uk", "united kingdom", "great britain"}
    evidence = {"base_location": base, "accepted_work_arrangements": arrangements}
    if arrangement == "hybrid" and location in london:
        pass
    elif arrangement == "remote" and location in uk:
        eligible = recurring_fact(recorded, "uk_remote_employment_eligible")
        if not eligible or eligible["value"].casefold() != "yes":
            return None
        evidence["uk_remote_employment_eligible"] = eligible
    else:
        return None
    return {
        "value": "confirmed",
        "source": "saved_standing_location_preferences",
        "evidence": evidence,
    }


def reusable_uk_answer(row, recorded):
    label = normalise_label(row["label"])
    exact_prompts = {
        "are you legally authorized to work in the united kingdom": "uk_work_authorisation",
        "are you legally authorised to work in the united kingdom": "uk_work_authorisation",
        "are you legally authorized to work in the uk": "uk_work_authorisation",
        "are you legally authorised to work in the uk": "uk_work_authorisation",
        "are you eligible to work in the uk": "uk_work_authorisation",
        "do you have the right to work rtw in the uk": "uk_work_authorisation",
        "do you have the right to work in the uk": "uk_work_authorisation",
        "will you now or in the future require employment visa sponsorship": (
            "uk_visa_sponsorship_required"
        ),
        "will you need a work visa sponsorship to work in the uk": ("uk_visa_sponsorship_required"),
    }
    key = exact_prompts.get(label)
    if key is None and row.get("type") in {"text", "textarea", "tel"}:
        key = {
            "address line 1": "address_line_1",
            "town or city": "address_town_city",
            "postcode": "address_postcode",
            "notice period": "notice_period",
        }.get(label)
    return recurring_fact(recorded, key) if key else None


class ScreeningAnswer(Contract):
    question_id: Text
    value: Text = Field(max_length=2000)
    source: Text = Field(max_length=300)
    scope: Literal["application", "recurring"] = "application"
    category: Literal[
        "work_authorisation",
        "sponsorship",
        "notice_period",
        "salary",
        "location",
        "remote_preferences",
        "technical_experience",
        "declaration",
        "other",
    ] = "other"


class Confirmation(Contract):
    kind: Literal[
        "candidate_submission",
        "employer_confirmation_page",
        "employer_reference",
        "verified_application_status",
        "acknowledgement_email",
        "confirmed_not_received",
        "synthetic_confirmation",
    ]
    reference: Text = Field(max_length=500)
    observed_at: AwareDatetime
    screenshot: Text | None = None


def submission_compatibility_blocker(observation):
    """Require a public, unauthenticated form before automatic submission."""
    if observation and observation.get("availability") == "open" and (
        not observation.get("form_accessible")
        or observation.get("authentication") != "not_observed"
    ):
        return "automatic_submission_compatibility_unverified"
    return None


def now():
    return datetime.now(UTC).isoformat()


def answers(repo, app_id):
    return {
        question: json.loads(payload) | {"confirmed_at": stamp}
        for question, payload, stamp in repo.db.execute(
            "SELECT question_id,payload,confirmed_at FROM submission_answers "
            "WHERE scope IN (0,?) ORDER BY CASE WHEN scope=0 THEN 0 ELSE 1 END, id",
            (app_id,),
        )
    }


def _record_answer(repo, app_id, answer, *, preserve_same_value=False):
    repo.get(app_id)
    if answer.question_id not in SPECIAL | REUSABLE.keys() and not re.fullmatch(
        r"browser-[a-f0-9]{20}", answer.question_id
    ):
        raise QueueError("Screening answer must identify an exact browser field")
    if answer.question_id in REUSABLE:
        if answer.scope != "recurring" or answer.category != REUSABLE[answer.question_id]:
            raise QueueError("Reusable screening facts require their matching recurring category")
    if answer.question_id in SPECIAL:
        if answer.scope != "application" or answer.value not in {"confirmed", "declined"}:
            raise QueueError(
                "Location fit and suitability exceptions require an application decision"
            )
    if answer.category == "declaration" and answer.scope != "application":
        raise QueueError("Declarations require an application-specific confirmation")
    scope = 0 if answer.scope == "recurring" else app_id
    payload = answer.model_dump_json()
    db = repo.db
    row = db.execute(
        "SELECT payload,confirmed_at FROM submission_answers WHERE scope=? AND question_id=? "
        "ORDER BY id DESC LIMIT 1",
        (scope, answer.question_id),
    ).fetchone()
    if row and preserve_same_value:
        previous = json.loads(row[0])
        if previous["value"] == answer.value:
            # A same-value correction preserves the original confirmation/provenance.
            return {key: value for key, value in previous.items() if key != "value"} | {
                "confirmed_at": row[1]
            }
    if row and row[0] == payload:
        stamp = row[1]
    else:
        stamp = now()
        db.execute(
            "INSERT INTO submission_answers VALUES (NULL,?,?,?,?)",
            (scope, answer.question_id, payload, stamp),
        )
    return answer.model_dump(mode="json", exclude={"value"}) | {"confirmed_at": stamp}


def record_answer(repo, app_id, answer):
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        return _record_answer(repo, app_id, answer)


def record_answer_correction(queue, app_id, answer, *, recurring_answer=None, validate=None):
    """Save the candidate's exact correction and revoke old approval atomically."""
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app = repo.get(app_id)
        if app.state in {State.SUBMITTING, State.UNVERIFIED, State.SUBMITTED}:
            raise QueueError("Reconcile the existing attempt before changing answers")
        if validate:
            validate(app)
        before = answers(repo, app_id)
        if recurring_answer is not None:
            _record_answer(repo, app_id, recurring_answer, preserve_same_value=True)
        result = _record_answer(repo, app_id, answer, preserve_same_value=True)
        changed = before != answers(repo, app_id)
        invalidated = 0
        if changed:
            invalidated = db.execute(
                "UPDATE submission_approvals SET invalidated_at=? WHERE application_id=? "
                "AND invalidated_at IS NULL",
                (now(), app_id),
            ).rowcount
            if app.state == State.APPROVED:
                repo.save(
                    app.model_copy(
                        update={
                            "state": State.REVIEW,
                            "approved_version": None,
                            "approved_fingerprint": None,
                        }
                    )
                )
            repo.event(
                app_id,
                "screening_answer_corrected",
                {"question_id": answer.question_id, "approval_invalidated": bool(invalidated)},
            )
    return result | {"changed": changed, "approval_invalidated": bool(invalidated)}


def answer_valid(row, value):
    if row.get("choices"):
        return value in row["choices"]
    if row["type"] in {"checkbox", "radio"} or (
        row["type"] == "combobox"
        and row["category"] == "personal_confirmation"
        and re.match(r"^(?:are|do|will|can|have|is)\b", row["label"], re.I)
    ):
        return value.casefold() in {"yes", "no"}
    if row["type"] == "email":
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value))
    if row["type"] == "number":
        return bool(re.fullmatch(r"\d+(?:\.\d+)?", value))
    return True


def review(queue, app_id, *, manual=False):
    repo = queue.repo
    app = repo.get(app_id)
    view = queue.view(app)
    job = view["vacancy"]
    observation = latest_observation(repo, app_id)
    current = view.get("employer_availability")
    recorded = answers(repo, app_id)
    blockers = [issue for issue in view["issues"] if not issue.startswith("assessment_")]
    if not observation or not current or not job or job.availability != "open":
        blockers.append("employer_open_form_unverified")
    elif compatibility := submission_compatibility_blocker(observation):
        blockers.append(compatibility)
    if not observation or not observation.get("destination_fingerprint"):
        blockers.append("exact_destination_requires_fresh_inspection")
    elif observation["destination_fingerprint"] != fingerprint(observation["destination"]):
        blockers.append("exact_destination_cannot_be_replayed_without_private_parameters")
    if not observation or observation["platform"] != "greenhouse":
        blockers.append("submission_platform_inspection_only")
        if observation and "ashby_submission_requires_captcha_review" in observation.get(
            "browser_blockers", []
        ):
            blockers.append("ashby_submission_requires_captcha_review")
    elif len(observation.get("native_submission_forms", [])) != 1:
        blockers.append("greenhouse_native_final_action_unverified")
    if (
        view["effective_score"] is None
        and recorded.get("suitability_exception", {}).get("value") != "confirmed"
    ):
        blockers.append("suitability_missing_or_exception_unconfirmed")
    fields = observation["fields"] if observation else []
    derived_location_fit = saved_location_fit(job, recorded)
    if recorded.get("location_fit", {}).get("value") != "confirmed" and not derived_location_fit:
        blockers.append("candidate_location_and_working_constraints_unconfirmed")
    profile = {}
    documents = {}
    material_url = None
    result = quality_status(queue, app)
    if result["outcome"] not in PASSING:
        blockers.append("materials_quality_not_current")
    if app.materials_version:
        _, response = load_materials(repo, app_id, app.materials_version)
        try:
            request = queue.load_request(app_id, response.source_request_id)
        except ValidationError:
            # Retain historical records, but never use unvalidated preparation
            # evidence or offer its exports as a current application package.
            request = None
            blockers.append("preparation_record_requires_revalidation")
        if request is not None:
            profile = next(
                (e.record for e in request.evidence if e.record.get("kind") == "profile"), {}
            )
        if request is not None and isinstance(response, NativeHostedResponse):
            material_url = response.native_document.copy_identity.document_url
            if result["outcome"] in PASSING:
                exports = native_exports(repo, app_id, app.materials_version, response)
                documents = {"cv": next(f for f in exports["files"] if f.endswith(".pdf"))}
    disclosures = map_disclosures(fields, profile, {}, documents.get("cv"))
    from .cover_letters import attachments

    letters = attachments(queue, app, job, observation)
    if any(row["type"] == "file" and row["category"] == "cover_letter" for row in disclosures):
        blockers.append("additional_attachments_require_manual_submission")
    for row in disclosures:
        if letter := letters.get(row["id"]):
            row.update(value=letter["path"], action="preview", attachment_sha256=letter["sha256"],
                       attachment_text_fingerprint=letter["text_fingerprint"])
        item = recorded.get(row["id"])
        reusable = (
            reusable_uk_answer(row, recorded)
            if item is None
            and job
            and (
                re.search(
                    r"\b(?:uk|united kingdom|england|scotland|wales|northern ireland)\b",
                    job.location or "",
                    re.I,
                )
            )
            else None
        )
        item = item or reusable
        consent = bool(re.search(r"marketing|newsletter|promotional", row["label"], re.I))
        if item and not consent:
            if (
                row["category"] == "personal_confirmation"
                and item["scope"] != "application"
                and not reusable
            ):
                blockers.append(f"personal_confirmation_required:{row['id']}")
            elif not answer_valid(row, item["value"]):
                blockers.append(f"invalid_screening_answer:{row['id']}")
            elif re.search(r"(?:right|authori[sz]ed) to work", row["label"], re.I) and (
                item["value"].casefold() == "no"
            ):
                blockers.append(f"candidate_work_authorisation_not_met:{row['id']}")
            elif row["type"] == "file":
                blockers.append(f"unapproved_attachment:{row['id']}")
            else:
                row["value"] = item["value"]
                row["answer_provenance"] = item
        if "driving distance" in row["label"].casefold():
            row["review_note"] = "Confirm whether proximity is a condition of this vacancy"
        if row["requirement"] == "required" and (
            not row["value"] or row["type"] == "checkbox" and row["value"].casefold() != "yes"
        ):
            blockers.append(f"required_field_unresolved:{row['id']}")
        elif row["requirement"] == "unknown" and not row["value"] and not consent:
            row["review_note"] = "Confirm whether this field is required before live execution"
    applicable = {key: recorded[key] for key in sorted(SPECIAL & recorded.keys())}
    if derived_location_fit:
        applicable["location_fit"] = derived_location_fit
    snapshot = {
        "application_id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "employer": job.employer if job else None,
        "role": job.title if job else None,
        "requisition_id": job.employer_requisition_id if job else None,
        "destination": observation["destination"] if observation else None,
        "destination_fingerprint": observation.get("destination_fingerprint")
        if observation
        else None,
        "browser_fingerprint": observation["fingerprint"] if observation else None,
        "platform": observation["platform"] if observation else None,
        "native_submission_forms": observation.get("native_submission_forms", [])
        if observation
        else [],
        "materials_version": app.materials_version,
        "materials_fingerprint": app.materials_fingerprint,
        "quality_fingerprint": result.get("fingerprint"),
        "materials_url": material_url,
        "candidate_fingerprint": queue.candidates.fingerprint,
        "candidate_location": profile.get("location"),
        "suitability_score": view["effective_score"],
        "vacancy_location": job.location if job else None,
        "working_arrangement": job.working_arrangement if job else None,
        "decisions": applicable,
        "fields": disclosures,
    }
    if not disclosures:
        blockers.append("application_fields_unverified")
    if manual:
        snapshot["submission_mode"] = "manual"
        platform_blockers = {
            "additional_attachments_require_manual_submission",
            "submission_platform_inspection_only",
            "greenhouse_native_final_action_unverified",
            "ashby_submission_requires_captcha_review",
        }
        if not platform_blockers.intersection(blockers):
            blockers.append("manual_fallback_not_required")
        if observation and observation.get("authentication") == "required":
            blockers.append("manual_authentication_required")
        blockers = [item for item in blockers if item not in platform_blockers]
    return {
        "snapshot": snapshot,
        "fingerprint": fingerprint(snapshot),
        "blockers": sorted(set(blockers)),
        "browser_availability": view.get("employer_availability"),
        "discovery_availability": view.get("discovery_availability"),
    }


def preflight(queue, app_id, *, manual=False):
    result = review(queue, app_id, manual=True) if manual else review(queue, app_id)
    approval = latest_approval(queue.repo, app_id)
    current = bool(
        approval
        and approval[1] == result["fingerprint"]
        and not result["blockers"]
        and queue.repo.get(app_id).state == State.APPROVED
    )
    return result | {
        "approval_current": current,
        "attempts": attempts(queue.repo, app_id),
        "ready_for_execution": current,
        "execution_blockers": [
            *([] if current else ["current_explicit_approval_required"]),
        ],
    }


def advance_to_review(
    queue, app_id, *, checked=None, reference="Required application checks complete"
):
    """Advance only to review, never approval or submission; use current preflight."""
    from .application_queue import TRANSITIONS

    app = queue.repo.get(app_id)
    if not app.materials_version or app.state not in {
        State.REVIEW,
        State.ASSESSMENT_REQUIRED,
        State.QUEUED,
        State.PREPARING,
        State.NEEDS_INPUT,
        State.MATERIALS_READY,
    }:
        return False
    if checked is None:
        checked = preflight(queue, app_id)
        if checked["blockers"]:
            checked = preflight(queue, app_id, manual=True)
    if (
        checked.get("blockers") != []
        or checked["snapshot"].get("materials_version") != app.materials_version
    ):
        return False
    targets = {
        State.ASSESSMENT_REQUIRED: State.QUEUED,
        State.QUEUED: State.PREPARING,
        State.PREPARING: State.MATERIALS_READY,
        State.NEEDS_INPUT: State.MATERIALS_READY,
        State.MATERIALS_READY: State.REVIEW,
    }
    while app.state in targets:
        target = targets[app.state]
        if target not in TRANSITIONS[app.state]:
            return False
        try:
            app = queue.transition(app_id, app.state, target, reference=reference)
        except QueueError:
            return False
    return app.state == State.REVIEW


def latest_approval(repo, app_id):
    return repo.db.execute(
        "SELECT id,fingerprint,snapshot FROM submission_approvals WHERE application_id=? "
        "AND invalidated_at IS NULL ORDER BY id DESC LIMIT 1",
        (app_id,),
    ).fetchone()


def approve(queue, app_id, expected, reference, *, manual=False):
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        current = review(queue, app_id, manual=True) if manual else review(queue, app_id)
        app = repo.get(app_id)
        if current["blockers"] or current["fingerprint"] != expected:
            raise QueueError("Review the current unblocked application snapshot before approving")
        if app.state not in {State.REVIEW, State.APPROVED}:
            raise QueueError("Application must be ready for review")
        row = latest_approval(repo, app_id)
        if row and row[1] == expected:
            return {"approval_id": row[0], "fingerprint": expected}
        db.execute(
            "UPDATE submission_approvals SET invalidated_at=? WHERE application_id=? "
            "AND invalidated_at IS NULL",
            (now(), app_id),
        )
        approval_id = db.execute(
            "INSERT INTO submission_approvals VALUES (NULL,?,?,?,?,?,NULL)",
            (app_id, expected, json.dumps(current["snapshot"]), reference, now()),
        ).lastrowid
        repo.save(
            app.model_copy(
                update={
                    "state": State.APPROVED,
                    "approved_version": app.materials_version,
                    "approved_fingerprint": app.materials_fingerprint,
                }
            )
        )
        repo.event(app_id, "submission_snapshot_approved", {"approval_id": approval_id})
    return {"approval_id": approval_id, "fingerprint": expected}


def invalidate(queue, app_id):
    with queue.repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        app = queue.repo.get(app_id)
        if app.state in {State.SUBMITTING, State.UNVERIFIED, State.SUBMITTED}:
            raise QueueError("Reconcile the existing attempt before changing approval")
        changed = db.execute(
            "UPDATE submission_approvals SET invalidated_at=? WHERE application_id=? "
            "AND invalidated_at IS NULL",
            (now(), app_id),
        ).rowcount
        if changed and app.state == State.APPROVED:
            queue.repo.save(
                app.model_copy(
                    update={
                        "state": State.REVIEW,
                        "approved_version": None,
                        "approved_fingerprint": None,
                    }
                )
            )
    return {"application_id": app_id, "invalidated": bool(changed)}


def attempts(repo, app_id):
    records = []
    for identifier, state, created, action, evidence in repo.db.execute(
        "SELECT id,state,created_at,action_at,evidence FROM submission_attempts "
        "WHERE application_id=? ORDER BY rowid",
        (app_id,),
    ):
        records.append(
            {
                "attempt_id": identifier,
                "state": state,
                "created_at": created,
                "action_at": action,
                "evidence": json.loads(evidence) if evidence else None,
            }
        )
    return records


def reserve(queue, app_id, expected, *, manual=False):
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        from .application_history import correction_masks

        _, corrected = correction_masks(repo, app_id)
        if any(
            row["state"] in ACTIVE and row["attempt_id"] not in corrected
            for row in attempts(repo, app_id)
        ):
            raise QueueError("An existing submission attempt must be reconciled")
        current = review(queue, app_id, manual=True) if manual else review(queue, app_id)
        app = repo.get(app_id)
        approval = latest_approval(repo, app_id)
        if (
            current["blockers"]
            or current["fingerprint"] != expected
            or not approval
            or approval[1] != expected
            or app.state != State.APPROVED
            or app.approved_version != app.materials_version
            or app.approved_fingerprint != app.materials_fingerprint
        ):
            raise QueueError("Submission requires a current matching candidate approval")
        identifier = uuid4().hex
        stamp = now()
        db.execute(
            "INSERT INTO submission_attempts VALUES (?,?,?,'submission_in_progress',?,?,NULL)",
            (identifier, app_id, approval[0], stamp, stamp if manual else None),
        )
        repo.save(app.model_copy(update={"state": State.SUBMITTING}))
        repo.event(
            app_id,
            "submission_attempt_reserved",
            {"attempt_id": identifier, "manual": manual},
        )
    return identifier, current["snapshot"]


def mark_action(queue, app_id, identifier, expected):
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        check = review(queue, app_id)
        approval = latest_approval(repo, app_id)
        if (
            check["blockers"]
            or check["fingerprint"] != expected
            or not approval
            or approval[1] != expected
        ):
            raise QueueError("Approved application data changed before the submission action")
        updated = db.execute(
            "UPDATE submission_attempts SET action_at=? WHERE id=? AND application_id=? "
            "AND state='submission_in_progress' AND action_at IS NULL AND approval_id=?",
            (now(), identifier, app_id, approval[0]),
        ).rowcount
        if updated != 1:
            raise QueueError("Submission action was already marked or attempt was reconciled")


def finish(queue, app_id, identifier, confirmation=None, *, recovery=False):
    repo = queue.repo
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        row = next(
            (item for item in attempts(repo, app_id) if item["attempt_id"] == identifier), None
        )
        if not row:
            raise QueueError("Submission attempt was not found")
        if row["state"] not in {"submission_in_progress", "submission_unverified"}:
            if confirmation and row["evidence"] != confirmation.model_dump(mode="json"):
                raise QueueError("Existing terminal confirmation cannot be replaced")
            return row
        if confirmation:
            if confirmation.observed_at > datetime.now(
                UTC
            ) or confirmation.observed_at < datetime.fromisoformat(
                row["action_at"] or row["created_at"]
            ):
                raise QueueError("Confirmation timestamp does not match the submission attempt")
            if recovery and confirmation.kind == "synthetic_confirmation":
                raise QueueError("Synthetic evidence cannot reconcile a live attempt")
            if (
                recovery
                and confirmation.kind == "confirmed_not_received"
                and row["action_at"]
                and datetime.now(UTC) - datetime.fromisoformat(row["action_at"])
                < timedelta(minutes=5)
            ):
                raise QueueError(
                    "Wait for any in-flight employer request to settle before clearing it"
                )
        if confirmation and confirmation.kind != "confirmed_not_received" and row["action_at"]:
            status = "confirmed_submitted"
        elif (
            confirmation
            and confirmation.kind == "confirmed_not_received"
            or (not row["action_at"] and not recovery)
        ):
            status = "confirmed_failure"
        else:
            status = "submission_unverified"
        evidence = confirmation.model_dump(mode="json") if confirmation else None
        if status == row["state"] and evidence == row["evidence"]:
            return row
        db.execute(
            "UPDATE submission_attempts SET state=?,evidence=? WHERE id=?",
            (status, json.dumps(evidence) if evidence else None, identifier),
        )
        app = repo.get(app_id)
        app_changes = {
            "state": STATES[status],
            "approved_version": None,
            "approved_fingerprint": None,
        }
        if status != "confirmed_failure":
            app_changes.update(
                history_status="previously_submitted"
                if status == "confirmed_submitted"
                else "submission_unverified",
                history_reference=f"submission-attempt:{identifier}",
            )
        elif app.history_reference == f"submission-attempt:{identifier}":
            app_changes.update(
                history_status="clear", history_reference=f"confirmed-failure:{identifier}"
            )
        repo.save(app.model_copy(update=app_changes))
        db.execute(
            "UPDATE submission_approvals SET invalidated_at=? WHERE application_id=? "
            "AND invalidated_at IS NULL",
            (now(), app_id),
        )
        repo.event(
            app_id, "submission_attempt_finished", {"attempt_id": identifier, "state": status}
        )
    return {
        "attempt_id": identifier,
        "state": status,
        "evidence": evidence,
        "created_at": row["created_at"],
        "action_at": row["action_at"],
    }


def approved_pdf_upload(queue, app_id, snapshot):
    """Derive transport metadata from the exact registered CV; no approval mutation."""
    fields = [row for row in snapshot["fields"] if row.get("type") == "file" and row.get("value")]
    if not fields:
        return None
    app = queue.repo.get(app_id)
    _, response = load_materials(queue.repo, app_id, app.materials_version)
    if not isinstance(response, NativeHostedResponse):
        raise QueueError("An exact registered tailored PDF is required")
    request = queue.load_request(app_id, response.source_request_id)
    profile = next(e.record for e in request.evidence if e.record.get("kind") == "profile")
    exports = native_exports(queue.repo, app_id, app.materials_version, response)
    pdf = next(f for f in exports["files"] if f.endswith(".pdf"))
    if any(row.get("category") != "cv" or row["value"] != pdf for row in fields):
        raise QueueError("The approved attachment does not match the registered CV PDF")
    return {
        "filename": cv_pdf_filename(
            profile["full_name"], request.vacancy.employer, request.vacancy.title
        ),
        "sha256": response.native_document.export_fingerprints["pdf"],
    }


def execute(queue, app_id, expected, adapter):
    identifier, snapshot = reserve(queue, app_id, expected)
    try:
        upload = approved_pdf_upload(queue, app_id, snapshot)
        transport = snapshot | {"cv_upload": upload} if upload else snapshot
        confirmation = adapter.submit(
            transport, lambda: mark_action(queue, app_id, identifier, expected)
        )
    except Exception:
        # Only a durable action marker can make an interrupted adapter attempt uncertain.
        return finish(queue, app_id, identifier)
    return finish(queue, app_id, identifier, confirmation)
