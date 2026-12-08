"""Versioned, read-only Site projection built from scoped SQLite records."""

import argparse
import base64
import gzip
import json
import os
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, timedelta
from pathlib import Path

from pydantic import ValidationError

from ..config import Settings
from ..models.application import State, fingerprint
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_history import effective_history, submission_status
from .application_queue import ApplicationQueue
from .application_submission import attempts, latest_approval
from .bridge import effective_policy
from .freshness import job_bucket
from .hq_scope import application_scope, employer_allowed, vacancy_scope
from .hq_workflow import preparation_states
from .local_hq import (
    answerable_fields,
    current_review,
    cv_progress,
    decision_token,
    missing_candidate_fields,
    policy_context,
    recurring_field,
    worker_blocked_actions,
)
from .materials import load_materials
from .native_cv import cv_pdf_filename, native_exports
from .quality import PASSING, latest_ats, quality_status

BLOCKED = {"expired", "review_required", "retry_exhausted", "blocked", "error", "failed"}
WAITING = {"queued", "awaiting_claim", "backoff", "worker_unverified"}
PREPARATION_PENDING_CHECKS = {
    "cv_not_prepared",
    "application_fields_unverified",
    "automatic_submission_compatibility_unverified",
    "employer_open_form_unverified",
    "exact_destination_requires_fresh_inspection",
    "submission_platform_inspection_only",
}
OUTCOMES = {"acknowledged", "assessment", "interview", "rejected", "withdrawn"}
REVIEW_ERRORS = (QueueError, OSError, ValueError, KeyError, TypeError)


def review_blocker_label(code, app, review):
    """Explain system-supplied CV fields without asking the candidate to refill them."""
    if not app.materials_version and code == "materials_quality_not_current":
        return "cv_not_prepared"
    if code.startswith("required_field_unresolved:"):
        field_id = code.split(":", 1)[1]
        field = next(
            (row for row in review.get("snapshot", {}).get("fields", []) if row["id"] == field_id),
            None,
        )
        if field and field.get("category") == "cover_letter":
            return "required_cover_letter_missing"
        if (
            not app.materials_version
            and field
            and field.get("category")
            in {
                "cv",
                "first_name",
                "last_name",
                "full_name",
                "email",
                "phone",
                "linkedin",
                "github",
            }
        ):
            return "prepared_cv_fields_pending"
    return code.split(":", 1)[0]


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def cover_letter_field(row, draft):
    """Expose only a current, quality-validated writing draft for candidate review."""
    if not draft:
        return row | {"draft_text": None, "draft_pdf_base64": None}
    if row.get("attachment_sha256") and row.get("value"):
        import hashlib

        content = Path(row["value"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != row["attachment_sha256"]:
            raise QueueError("Reviewed cover-letter PDF changed")
        return row | {
            "draft_text": draft,
            "draft_pdf_base64": base64.b64encode(content).decode("ascii"),
        }
    from .materials import write_pdf

    with tempfile.TemporaryDirectory(prefix="autoapply-cover-") as folder:
        pdf = Path(folder) / "cover-letter.pdf"
        write_pdf(pdf, draft, cv=False)
        encoded = base64.b64encode(pdf.read_bytes()).decode("ascii")
    return row | {"draft_text": draft, "draft_pdf_base64": encoded}


def submitted_cover_letters(queue, app):
    """Keep immutable approved attachments accessible during the manual handoff."""
    approved = queue.repo.db.execute(
        "SELECT a.fingerprint,a.snapshot FROM submission_attempts t "
        "JOIN submission_approvals a ON a.id=t.approval_id "
        "WHERE t.application_id=? ORDER BY t.rowid DESC LIMIT 1",
        (app.id,),
    ).fetchone()
    if not approved:
        return []
    snapshot = json.loads(approved[1])
    if (
        fingerprint(snapshot) != approved[0]
        or snapshot.get("materials_version") != app.materials_version
    ):
        raise QueueError("Approved attachment snapshot changed")
    drafts = []
    for (raw,) in queue.repo.db.execute(
        "SELECT r.payload FROM orchestration_responses r JOIN orchestration_requests q "
        "ON q.request_id=r.request_id WHERE r.status='completed' "
        "AND json_extract(q.payload,'$.application_id')=? "
        "AND json_extract(q.payload,'$.kind')='screening'",
        (app.id,),
    ):
        drafts.append(json.loads(raw).get("payload", {}).get("suggestions", {}))
    result = []
    for field in snapshot.get("fields", []):
        if field.get("category") != "cover_letter" or not field.get("attachment_sha256"):
            continue
        for suggestions in drafts:
            text = suggestions.get(field["id"])
            if text and fingerprint(text) == field.get("attachment_text_fingerprint"):
                result.append(cover_letter_field(field, text))
                break
    return result


@contextmanager
def read_context(settings, now=None):
    with ExitStack() as stack:

        def open_read(path):
            return stack.enter_context(closing(read_only(path)))

        vacancy_db = open_read(settings.database_path)
        app_db = open_read(settings.application_database_path)
        candidate_path = settings.candidate_database_path
        candidate = (
            CandidateRepository(open_read(candidate_path)) if candidate_path.is_file() else None
        )
        repo = ApplicationRepository(app_db, employer_scope=employer_allowed)
        queue = ApplicationQueue(
            repo,
            VacancyCatalog(vacancy_db),
            CandidateCatalog(candidate),
            max_age=timedelta(days=settings.assessment_max_age_days),
            now=now,
        )
        vacancies = vacancy_scope(vacancy_db)
        applications = application_scope(app_db, vacancy_db, vacancies)
        yield queue, vacancies, applications


def suitability(queue, job, view):
    assessment = (
        view["assessment"]
        if view
        else queue.vacancies.assessment(job, now=queue.now, max_age=queue.max_age)
    )
    effective = (
        view["effective_score"]
        if view
        else (assessment.score if assessment.reason == "current" else None)
    )
    source = (
        view.get("effective_assessment_source")
        if view
        else ("publisher" if effective is not None else None)
    )
    return {
        "score": effective if effective is not None else assessment.score,
        "status": "confirmed"
        if effective is not None
        else ("provisional" if assessment.score is not None else "unavailable"),
        "source": source,
        "reason": assessment.reason,
        "gaps": assessment.skills_gaps or [],
    }


def site_location(value):
    # The hosted schema limits the display location to 512 UTF-16 units.
    # Preserve authoritative location data; visibly abbreviate only its read model.
    if value is None or len(value.encode("utf-16-le")) <= 1024:
        return value
    return value.encode("utf-16-le")[:1022].decode("utf-16-le", errors="ignore") + "\u2026"


def vacancy_row(queue, vacancy_id, job, view):
    observation = view.get("employer_availability") if view else None
    verified_requisition = bool(job.requisition_verified and job.employer_requisition_id)
    return {
        "id": vacancy_id,
        "source_id": job.hiringcafe_id,
        "employer": job.employer,
        "title": job.title,
        "posted_at": job.posted_at.isoformat() if job.posted_at else None,
        "posting_bucket": job_bucket(job, queue.now),
        "location": site_location(job.location),
        "arrangement": job.working_arrangement,
        "salary": {
            "minimum": float(job.salary_minimum) if job.salary_minimum is not None else None,
            "maximum": float(job.salary_maximum) if job.salary_maximum is not None else None,
            "currency": job.currency,
            "frequency": job.salary_frequency,
        },
        "listing_url": str(job.hiringcafe_url) if job.hiringcafe_url else None,
        "verified_destination": (observation or {}).get("destination")
        or (
            str(job.canonical_application_url)
            if verified_requisition and job.canonical_application_url
            else None
        ),
        "description_gzip": base64.b64encode(
            gzip.compress(job.description.encode("utf-8"), mtime=0)
        ).decode("ascii")
        if job.description
        else None,
        "essential": job.essential_requirements or [],
        "desirable": job.desirable_requirements or [],
        "experience": job.experience_requirements or [],
        "minimum_years": job.minimum_years_experience,
        "requirements_summary": job.requirements_summary,
        "qualification_requirements": job.degree_requirements or [],
        "availability": job.availability,
        "verification": {
            "status": "employer_form"
            if observation
            else ("requisition" if verified_requisition else "unverified"),
            "at": observation["observed_at"] if observation else None,
        },
        "suitability": suitability(queue, job, view),
    }


def cv_row(queue, app):
    version = app.materials_version
    if not version:
        return None
    repo = queue.repo
    _, response = load_materials(repo, app.id, version)
    try:
        request = queue.load_request(app.id, response.source_request_id)
    except ValidationError:
        return {
            "version": version,
            "quality": "needs_review",
            "warnings": ["restore_verified_request_or_prepare_new_version_before_approval"],
            "blockers": ["preparation_record_requires_revalidation"],
            "document_url": None,
            "ats": None,
            "evidence_linked_claims": [],
        }
    quality = quality_status(queue, app)
    entry, assessed_at = latest_ats(repo, app.id, version)
    report = entry["report"] if entry else None
    link = None
    # A registered draft must be readable to resolve quality warnings; approval stays gated.
    if isinstance(response, NativeHostedResponse):
        copy = response.native_document.copy_identity
        registered = repo.db.execute(
            "SELECT document_id FROM application_native_cvs WHERE application_id=? "
            "AND materials_version=?",
            (app.id, version),
        ).fetchone()
        if registered == (copy.document_id,):
            link = f"https://docs.google.com/document/d/{copy.document_id}/edit"
    pdf_data = None
    if isinstance(response, NativeHostedResponse):
        try:
            exports = native_exports(repo, app.id, version, response)["files"]
            pdf = next((Path(f) for f in exports if f.lower().endswith(".pdf")), None)
            if pdf and pdf.stat().st_size <= 2_000_000:
                pdf_data = base64.b64encode(pdf.read_bytes()).decode("ascii")
        except (OSError, ValueError, QueueError):
            pass
    profile = next((e.record for e in request.evidence if e.record.get("kind") == "profile"), {})
    filename = cv_pdf_filename(
        profile.get("full_name", "Candidate"), request.vacancy.employer, request.vacancy.title
    )
    return {
        "pdf_filename": filename,
        "pdf_base64": pdf_data,
        "version": version,
        "quality": quality["outcome"],
        "warnings": sorted({code.split(":", 1)[0] for code in quality.get("warnings", [])}),
        "blockers": sorted({code.split(":", 1)[0] for code in quality.get("blockers", [])}),
        "document_url": link,
        "text": response.cv_content or "",
        "ats": {
            "provider": report.provider,
            "at": assessed_at,
            "initial_structure": report.initial.structure_score,
            "final_structure": report.final.structure_score,
            "initial_keywords": report.initial.keyword_match_rate,
            "final_keywords": report.final.keyword_match_rate,
        }
        if report
        else None,
        "evidence_linked_claims": [
            claim.text
            for claim in getattr(response, "claim_evidence", [])
            if claim.text
            in {
                line.strip().removeprefix("- ").strip()
                for line in (response.cv_content or "").splitlines()
            }
        ]
        if quality.get("evidence_reviewed") and quality["outcome"] in PASSING
        else [],
    }


def pipeline_stage(state, submission, current_approval, ready, questions, preparation, blockers):
    if submission == "confirmed":
        return "confirmed_submission"
    if submission == "uncertain":
        return "submission_uncertain"
    if state in {State.CLOSED, State.WITHDRAWN}:
        return "closed"
    if current_approval:
        return "approved"
    if ready:
        return "ready_for_review"
    if preparation == "awaiting_worker":
        return "processing"
    if questions:
        return "needs_candidate_input"
    if preparation in BLOCKED or state == State.FAILED or blockers:
        return "system_blocked"
    return "awaiting_preparation"


def safe_progress(queue, settings, app):
    try:
        return cv_progress(queue, settings, app) if settings else None
    except REVIEW_ERRORS:
        return None


def application_row(queue, app, vacancy_id, view, preparation, allowed, settings=None):
    db = queue.repo.db
    history = effective_history(queue.repo, app, view["vacancy"])
    outcomes = (
        sorted(
            {
                item["status"]
                for item in history["evidence"]
                if item["status"] in OUTCOMES
                and item["confidence"] == "exact"
                and not item.get("conflict")
            }
        )
        if history["confidence"] == "exact"
        else []
    )
    submission = submission_status(queue.repo, app, history)

    questions, blockers = [], []
    fields, snapshot = [], None
    approval, ready = False, False
    try:
        quality = cv_row(queue, app)
    except REVIEW_ERRORS:
        quality = {
            "version": app.materials_version,
            "quality": "review_data_unavailable",
            "warnings": [],
            "blockers": ["review_data_unavailable"],
            "document_url": None,
            "ats": None,
            "evidence_linked_claims": [],
        }
    try:
        if submission == "none" and app.state not in {State.CLOSED, State.WITHDRAWN, State.FAILED}:
            if app.materials_version or view.get("employer_availability"):
                review, manual = current_review(queue, app.id)
                fields = answerable_fields(app, review) if "snapshot" in review else []
                if settings and any(row.get("category") == "cover_letter" for row in fields):
                    from .application_browser import latest_observation
                    from .local_hq import screening_suggestions

                    observation = latest_observation(queue.repo, app.id)
                    suggestions = (
                        screening_suggestions(queue, settings, app, view["vacancy"], observation)
                        if observation
                        else {}
                    )
                    fields = [
                        cover_letter_field(row, suggestions.get(row["id"]))
                        if row.get("category") == "cover_letter"
                        else row
                        for row in fields
                    ]
                snapshot = {"fingerprint": review.get("fingerprint", ""), "manual": manual}
                destination = review.get("snapshot", {}).get("destination")
                if destination and not review["blockers"] and destination.startswith("https://"):
                    snapshot["employer_url"] = destination
                required = missing_candidate_fields(app, review)
                questions = [row["label"] for row in required]
                candidate_requirements = {
                    f"required_field_unresolved:{row['id']}" for row in required
                }
                review_blockers = review["blockers"]
                if "candidate_location_and_working_constraints_unconfirmed" in review_blockers:
                    questions.append("Confirm location and working requirements")
                blockers.extend(
                    review_blocker_label(code, app, review)
                    for code in review_blockers
                    if code != "candidate_location_and_working_constraints_unconfirmed"
                    and code not in candidate_requirements
                )
                ready = bool(quality and quality["quality"] in PASSING and not review_blockers)
                if app.state == State.APPROVED:
                    approval = review["approval_current"]
            if app.history_status == "unknown" and history["outcome"] in {
                "history_unavailable",
                "no_matching_record",
            }:
                questions.append("Confirm whether you previously applied")
            if app.state == State.NEEDS_INPUT and not questions:
                blockers.append("candidate_input_requirements_unverified")
    except REVIEW_ERRORS:
        blockers.append("review_data_unavailable")

    if submission != "none":
        try:
            fields = submitted_cover_letters(queue, app)
        except REVIEW_ERRORS:
            blockers.append("review_data_unavailable")

    blockers.extend(view["issues"])
    if quality:
        blockers.extend(quality["blockers"])
    if preparation in BLOCKED:
        blockers.append("preparation_" + preparation)
    elif preparation == "completed" and not quality:
        blockers.append("preparation_result_unverified")
    if app.state == State.PREPARING and not preparation:
        blockers.append("preparation_status_unverified")
    if app.state == State.FAILED:
        blockers.append("application_failed")
    if app.state == State.APPROVED and not approval:
        blockers.append("approval_no_longer_current")
        ready = False
    # A pending request is distinct from a blocker, even if the vacancy needs rechecking.
    stage_blockers = (
        blockers
        if preparation not in WAITING
        else [code for code in blockers if code not in view["issues"]]
    )
    if preparation in WAITING and not quality and app.state != State.FAILED:
        # CV/form readiness is checked after private preparation. Keep the
        # requirements in the projection, but do not report normal waiting as
        # a failed workflow. Genuine preparation/data errors still block.
        stage_blockers = [code for code in stage_blockers if code not in PREPARATION_PENDING_CHECKS]
    stage = pipeline_stage(
        app.state, submission, approval, ready, questions, preparation, stage_blockers
    )
    approval_row = latest_approval(queue.repo, app.id) if app.state == State.APPROVED else None
    history_events = [
        {"action": action, "at": at}
        for action, at in db.execute(
            "SELECT action,recorded_at FROM application_events WHERE application_id=? "
            "ORDER BY id DESC LIMIT 10",
            (app.id,),
        )
    ]
    review_group = None
    if submission == "uncertain" or questions:
        review_group = "Needs your answer"
    elif approval:
        review_group = "Approved and awaiting submission"
    elif ready or (
        quality
        and app.state == State.APPROVED
        and blockers
        and set(blockers) == {"approval_no_longer_current"}
    ):
        review_group = "Ready for review"
    elif quality and quality["quality"] in PASSING:
        review_group = "Ready for review"
    group = (
        "applied"
        if submission == "confirmed"
        else "closed"
        if stage == "closed"
        else "review"
        if review_group
        else "preparing"
    )
    employer_url = None
    if settings:
        from .orchestration import inspection_target

        try:
            target = inspection_target(
                queue,
                settings.orchestration_directory,
                app,
                view["vacancy"],
                respect_cooldown=False,
            )
            if target and target.hiringcafe_id == app.hiringcafe_id:
                employer_url = str(target.url)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    blocked_actions = worker_blocked_actions(queue, app.id)
    return {
        "id": app.id,
        "employer_url": employer_url,
        "pending_attempts": [
            a["attempt_id"]
            for a in attempts(queue.repo, app.id)
            if a["state"] in {"submission_in_progress", "submission_unverified"}
            and a.get("action_at")
        ],
        "selected": bool(
            app.materials_version
            or db.execute(
                "SELECT 1 FROM application_events WHERE application_id=? AND action IN "
                "('private_preparation_interest') LIMIT 1",
                (app.id,),
            ).fetchone()
        ),
        "progress": safe_progress(queue, settings, app),
        "fields": [{**row, "can_remember": bool(recurring_field(row))} for row in fields],
        "review_snapshot": snapshot,
        "candidate_action_blocked": bool(blocked_actions),
        "blocked_actions": blocked_actions,
        "workflow_group": group,
        "review_group": review_group,
        "local_controls": {
            "token": decision_token(queue, app, view["vacancy"]),
            "policy": policy_context(queue, settings)[2] if settings else None,
        },
        "vacancy_id": vacancy_id,
        "stage": stage,
        "priority": app.manual_priority,
        "preparation": preparation,
        "policy_allows": allowed,
        "eligibility": "attention" if view["issues"] else "no_reported_issues",
        "blockers": sorted(set(blockers)),
        "questions": list(dict.fromkeys(questions)),
        "review_ready": ready,
        "cv": quality,
        "approval": "current"
        if approval
        else ("needs_recheck" if approval_row or app.state == State.APPROVED else "none"),
        "submission": submission,
        "history": {"status": history["outcome"], "outcomes": outcomes, "events": history_events},
    }


def preferences(candidates):
    records = [
        record
        for record, _, _ in candidates.entries.values()
        if record.verification in {"verified", "self_reported"}
    ]
    return {
        "salary_floor_gbp": candidates.salary_floor,
        "locations": sorted(
            {item for rec in records if rec.kind == "preferences" for item in rec.locations or []}
        ),
        "arrangements": sorted(
            {
                item
                for rec in records
                if rec.kind == "preferences"
                for item in rec.arrangements or []
            }
        ),
        "qualifications": sorted({rec.qualification for rec in records if rec.kind == "education"}),
    }


def preparation_policy(queue, settings, application_ids):
    row = queue.repo.db.execute(
        "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return {"status": "inactive", "expires_at": None, "application_ids": []}
    policy = effective_policy(queue.repo, row, eligible_ids=application_ids)
    status = "active"
    if policy.expires_at <= queue.now:
        status = "expired"
    elif policy.master_document_id != settings.google_cv_document_id or (
        policy.private_folder_id != settings.bridge_folder_id
    ):
        status = "scope_unverified"
    return {
        "status": status,
        "expires_at": stamp(policy.expires_at),
        "application_ids": sorted(set(policy.application_ids) & set(application_ids))
        if status == "active"
        else [],
    }


def projection(settings, *, now=None, sample_ids=None):
    with read_context(settings, now) as (queue, vacancies, application_ids):
        if sample_ids is not None:
            application_ids = {
                key: value for key, value in application_ids.items() if key in sample_ids
            }
            vacancies = {
                key: value for key, value in vacancies.items() if key in application_ids.values()
            }
        policy = preparation_policy(queue, settings, application_ids)
        preparation = preparation_states(
            queue.repo.db, queue.now, set(application_ids), confirm_worker_claim=True
        )
        app_rows, primary_views = [], {}
        for app_id, vacancy_id in application_ids.items():
            app = queue.repo.get(app_id)
            view = queue.view(app)
            if not view["vacancy"] or not employer_allowed(view["vacancy"].employer):
                continue
            app_rows.append(
                application_row(
                    queue,
                    app,
                    vacancy_id,
                    view,
                    preparation.get(app.id),
                    app.id in policy["application_ids"],
                    settings,
                )
            )
            primary_views.setdefault(vacancy_id, view)

        rows = []
        for vacancy_id, (source_id, _) in vacancies.items():
            view = primary_views.get(vacancy_id)
            job = view["vacancy"] if view else queue.vacancies.jobs.get(source_id)
            if job and employer_allowed(job.employer):
                rows.append(vacancy_row(queue, vacancy_id, job, view))
        waiting = [
            row
            for row in app_rows
            if row.get("selected")
            and row["submission"] == "none"
            and row["stage"] != "closed"
            and any(
                code in row["blockers"]
                for code in (
                    "vacancy_unknown",
                    "employer_open_form_unverified",
                    "application_fields_unverified",
                )
            )
        ]
        if waiting:
            from .destination_recovery import recovery_plan, verification_progress

            plan = recovery_plan(
                queue, settings.orchestration_directory, 100000, views=primary_views.values()
            )
            duplicate_ids = {i for group in plan["potential_duplicate_groups"] for i in group}
            for row in waiting:
                row["verification_progress"] = verification_progress(
                    queue, settings, row["id"], duplicate_ids
                )
                if (
                    "application_fields_unverified" in row["blockers"]
                    and row["verification_progress"]["phase"] == "verification"
                ):
                    row["verification_progress"]["message"] = (
                        "The employer application form is not yet verified. "
                        "Open the employer job page to check whether "
                        "the application form is accessible. "
                        "The next eligible automatic check is shown below."
                    )
        row_ids = {row["id"] for row in rows}
        app_rows = [row for row in app_rows if row["vacancy_id"] in row_ids]
        policy["application_ids"] = sorted(
            set(policy["application_ids"]) & {row["id"] for row in app_rows}
        )
        sync = queue.vacancies.db.execute(
            "SELECT finished_at, json_extract(report,'$.status') FROM sync_attempts "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        successful = queue.vacancies.db.execute(
            "SELECT finished_at FROM sync_attempts "
            "WHERE json_extract(report,'$.status')='complete' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {
            "version": 2,
            "generated_at": stamp(queue.now),
            "vacancies": rows,
            "applications": app_rows,
            "preferences": preferences(queue.candidates),
            "policy": policy,
            "health": {
                "discovery_status": sync[1] if sync else "unavailable",
                "discovery_last_attempt": sync[0] if sync else None,
                "discovery_last_success": successful[0] if successful else None,
                "worker_status": "active_request"
                if "awaiting_worker" in preparation.values()
                else "unverified",
            },
        }


def publish_preview(settings, port, secret, *, sample_ids=None):
    """One-shot projection to the isolated preview using the existing HTTPS adapter protocol."""
    from .hq_transport import send_projection_request

    if type(port) is not int or not 1 <= port <= 65535 or not secret:
        raise ValueError("Local preview port and an isolated service secret are required")
    data = projection(settings, sample_ids=sample_ids)
    response = send_projection_request(
        f"http://127.0.0.1:{port}", {"kind": "read_projection", "projection": data}, secret
    )
    if response.get("status") not in {"accepted", "unchanged"}:
        raise ValueError("Preview did not acknowledge the read projection")
    return response["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview-port", type=int, required=True)
    args = parser.parse_args()
    try:
        status = publish_preview(Settings(), args.preview_port, os.environ.get("HQ_AGENT_SECRET"))
    except (OSError, ValueError, QueueError) as exc:
        parser.exit(1, "Projection update needs attention: " + type(exc).__name__ + "\n")
    print("Preview projection " + status)


if __name__ == "__main__":
    main()
