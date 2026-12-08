"""Candidate-operated local HQ. No external listener or employer writes on page load."""
# ruff: noqa: E501 -- Inline HTML/CSS literals retain natural structure.

import argparse
import html
import json
import re
import secrets
import sqlite3
import webbrowser
from contextlib import ExitStack, closing, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from ..config import Settings
from ..models.application import State, fingerprint
from ..models.native_cv import NativeHostedResponse
from ..models.orchestration import OrchestrationRequest, OrchestrationResponse, ScreeningResponse
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_browser import latest_observation, screening_questions
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_history import BLOCKING, effective_history, prepared_evidence
from .application_queue import STOP, SUBMISSION, TRANSITIONS, ApplicationQueue
from .application_submission import (
    REUSABLE,
    Confirmation,
    ScreeningAnswer,
    advance_to_review,
    answer_valid,
    answers,
    approve,
    attempts,
    execute,
    finish,
    invalidate,
    normalise_label,
    preflight,
    record_answer,
    record_answer_correction,
    reserve,
)
from .bridge import (
    PreparationPolicy,
    active_policy_row,
    authorise_interest,
    effective_policy,
    interest_ids,
)
from .destination_recovery import candidate_status, stage_candidate
from .freshness import LABELS, job_bucket, posted_label
from .freshness import rank as freshness_rank
from .greenhouse_submission import GreenhouseSubmission
from .history_review import apply_decisions, identity
from .hq import prepare
from .hq_workflow import preparation_states
from .materials import load_materials
from .native_cv import cv_pdf_filename, native_exports
from .orchestration import read_json, runner_lock, safe_write, vacancy_payload
from .private_preparation import eligibility_reason
from .quality import PASSING, quality_status
from .screening_evidence import screening_context, validate_screening_result
from .worker_claim import open_queue

PROTECTED = {"ncc group", "ncc group plc", "ncc group uk"}
EDITABLE = set(State) - STOP - SUBMISSION - {State.FAILED}
ACTIVE_STATES = {"published", "reserved", "review_required"}
RECURRING_FIELDS = {
    "address line 1": "address_line_1",
    "town or city": "address_town_city",
    "postcode": "address_postcode",
    "notice period": "notice_period",
}
TABS = {
    "today": "Today",
    "opportunities": "Opportunities",
    "review": "Review CVs",
    "processing": "In progress",
    "history": "History",
}
BLOCKER_TEXT = {
    "submission_history_unknown": "Confirm whether you have applied before",
    "vacancy_unknown": "Employer opening not yet verified",
    "vacancy_closed": "Vacancy is closed",
    "identity_collision": "Duplicate vacancy identity needs reconciliation",
    "history_duplicate_review": "Possible earlier application needs reconciliation",
    "submission_history_previously_submitted": "Already applied",
    "submission_history_submission_unverified": "Previous submission outcome is uncertain",
    "assessment_missing": "Suitability assessment pending",
    "assessment_stale": "Suitability assessment needs refreshing",
    "assessment_conflicting": "Suitability assessments conflict",
    "assessment_undated": "Suitability assessment date unverified",
    "outside_policy": "Outside the existing private-preparation permission",
    "description_missing": "Full job description not recovered",
    "employer_form_unverified": "Employer application form not yet verified",
    "recorded_video_requires_review": "Recorded video requires your own action",
    "materials_or_preparation_exists": "Preparation already requested",
    "materials_quality_not_current": "CV quality checks need review",
    "preparation_record_requires_revalidation": (
        "Stored preparation evidence failed validation. Restore its original verified request "
        "or prepare a new version before approval."
    ),
    "candidate_location_and_working_constraints_unconfirmed": "Confirm this role's location and working requirements",
    "employer_open_form_unverified": "Employer form needs fresh verification",
    "submission_platform_inspection_only": "This platform requires a manual application",
    "greenhouse_native_final_action_unverified": "Automatic submission is not supported for this form",
    "exact_destination_requires_fresh_inspection": "Application destination needs verification",
    "exact_destination_cannot_be_replayed_without_private_parameters": "Application destination requires private parameters",
    "application_fields_unverified": "Application fields not yet verified",
    "required_field_unresolved": "Required answer missing",
    "eligibility_unverified": "Complete the outstanding eligibility checks",
    "withdrawn": "Declined",
    "passed_with_warnings": "CV checked; warnings to review",
}
CSS = """
.cv-progress{margin:12px 0}.cv-progress progress{width:100%;height:12px;accent-color:var(--accent)}.cv-progress [hidden]{display:none!important}.cv-progress small{display:block;margin:4px 0}
:root{color-scheme:light;--ink:#182c3a;--muted:#647683;--line:#dce5e9;--accent:#186a61;--bg:#f3f6f7;--white:#fff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 "Segoe UI",system-ui,sans-serif}
a{color:#14645c;text-decoration:none}a:hover{text-decoration:underline}
header{background:#173942;color:white;padding:24px 0}header a{color:#d5eeeb}header h1{font-size:24px;margin:0}
.wrap{max-width:1190px;margin:auto;padding:0 24px}.head{display:flex;align-items:center;justify-content:space-between;gap:15px}
header p{margin:4px 0;color:#c4dfdf;font-size:13px}.local{font-size:12px;color:#c4dfdf}
main{padding-top:24px!important;padding-bottom:42px!important}.hero{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:20px}
h2{font-size:22px;margin:0 0 5px}h3{font-size:16px;margin:0 0 10px}.muted,small{color:var(--muted)}p{margin:6px 0 12px}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:18px 0}
.metric,.panel,.job{background:white;border:1px solid var(--line);border-radius:12px;padding:18px}
.metric span{font-size:13px;color:var(--muted)}.metric strong{display:block;font-size:27px;line-height:1.4}
nav{display:flex;gap:7px;flex-wrap:wrap;border-bottom:1px solid var(--line);margin:22px 0 18px}
nav a{padding:11px 14px;color:var(--muted);border-bottom:3px solid transparent;font-weight:600}
nav a.active{color:var(--accent);border-bottom-color:var(--accent)}
.toolbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 18px}.toolbar input{flex:1;min-width:180px}
input,select,textarea,button,.btn{font:inherit;border:1px solid #bccbd1;border-radius:7px;padding:9px 12px;background:white;color:var(--ink)}
textarea{width:100%;min-height:100px;resize:vertical}button,.btn{display:inline-block;cursor:pointer;font-size:14px;font-weight:600;text-align:center}
button.primary,.btn.primary{background:var(--accent);color:white;border-color:var(--accent)}
button.danger{color:#9f303b;border-color:#e4c8cc}.btn:hover{text-decoration:none;filter:brightness(.97)}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px}
.actions form{margin:0}.job{margin:0 0 11px;display:grid;grid-template-columns:1fr 125px;gap:18px}
.job h3{font-size:18px;margin:0}.job p{margin:5px 0}.fit{text-align:right;font-size:23px;font-weight:700;color:var(--accent)}
.fit small{display:block;font-size:11px;font-weight:400}.tag{font-size:12px;border:1px solid var(--line);border-radius:20px;padding:3px 9px;background:#f8fbfb;display:inline-block}
.note{border-left:3px solid #b78940;background:#fffaf0;padding:10px 13px;border-radius:5px;margin:12px 0;font-size:14px}
.success{border-left-color:var(--accent);background:#edf8f4}.error{border-left-color:#b54a53;background:#fff1f1}
.section{display:grid;grid-template-columns:1.15fr .85fr;gap:16px;align-items:start}.stack{display:grid;gap:16px}
.description{max-height:380px;overflow:auto;white-space:pre-wrap;font-size:14px;padding-right:10px}
dl{margin:0}dt{font-size:12px;color:var(--muted)}dd{margin:0 0 12px;overflow-wrap:anywhere}
.field{border-top:1px solid var(--line);padding:12px 0}.field label{display:block;font-weight:600;margin-bottom:6px}.field input:not([type=checkbox]){width:100%}
.field .value{white-space:pre-wrap;overflow-wrap:anywhere;background:#f5f8f9;border-radius:6px;padding:9px;margin:4px 0 8px}
.field .remember{font-weight:400;font-size:13px}.field select{max-width:100%}.field form{margin:0}
.scorepair{display:flex;gap:12px;align-items:center}.scorepair b{font-size:25px}.scorepair div{flex:1}
details{margin-top:10px}summary{cursor:pointer;font-weight:600;color:var(--accent)}ul{padding-left:20px;margin:8px 0}
.pager{display:flex;gap:10px;justify-content:center;margin-top:20px}.sr{position:absolute;left:-10000px}
@media(max-width:760px){.wrap{padding:0 14px}.metrics{grid-template-columns:repeat(2,1fr)}.section{grid-template-columns:1fr}.job{grid-template-columns:1fr}.fit{text-align:left}.hero{display:block}}
"""


def equal_token(value, expected):
    return (
        isinstance(value, str)
        and value.isascii()
        and isinstance(expected, str)
        and secrets.compare_digest(value, expected)
    )


def esc(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def protected(job):
    return (
        not job
        or normalise_label(job.employer) in PROTECTED
        or normalise_label(job.employer).startswith("ncc group ")
    )


def friendly(code):
    return BLOCKER_TEXT.get(code, code.replace("_", " ").replace(":", ": "))


def safe_link(url):
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return None
    if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
        return str(url)
    return None


def link(url, label, cls="btn"):
    url = safe_link(url)
    return (
        f'<a class="{esc(cls)}" target="_blank" rel="noopener noreferrer" href="{esc(url)}">{esc(label)}</a>'
        if url
        else ""
    )


def salary(job):
    if not job or not (job.salary_minimum or job.salary_maximum):
        return "Salary undisclosed"
    currency = "£" if job.currency == "GBP" else (job.currency or "") + " "
    lo, hi = job.salary_minimum, job.salary_maximum
    value = f"{currency}{lo:,.0f}" if lo is not None else ""
    if hi is not None and hi != lo:
        value += ("–" if value else "Up to ") + f"{currency}{hi:,.0f}"
    return value + (f" / {job.salary_frequency}" if job.salary_frequency else "")


@contextmanager
def writable_queue(settings, *, vacancy_writes=False):
    with ExitStack() as stack:
        db = stack.enter_context(
            closing(sqlite3.connect(settings.application_database_path, timeout=15))
        )
        db.execute("PRAGMA foreign_keys=ON")
        repo = ApplicationRepository(db)
        vacancy_db = (
            sqlite3.connect(settings.database_path, timeout=15)
            if vacancy_writes
            else read_only(settings.database_path)
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(vacancy_db)))
        candidates = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        yield ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )


def policy_context(queue, settings):
    row = active_policy_row(queue.repo)
    if not row:
        return set(), set(), None
    base = PreparationPolicy.model_validate_json(row[1])
    policy = effective_policy(queue.repo, row)
    if (
        policy.expires_at <= datetime.now(UTC)
        or policy.master_document_id != settings.google_cv_document_id
        or policy.private_folder_id != settings.bridge_folder_id
    ):
        return set(), set(), None
    return (
        set(policy.application_ids),
        interest_ids(queue.repo, row),
        fingerprint([row[0], fingerprint(base.model_dump(mode="json"))]),
    )


def policy_ids(queue, settings):
    return policy_context(queue, settings)[0]


INTEREST_CONFIRM = (
    "Authorise private CV and application-answer preparation for this exact vacancy, "
    "using the existing approved career evidence, after eligibility checks? "
    "This does not authorise submission."
)


def processing_label(app, view, state, reason, nominated):
    if state in {"expired", "review_required", "retry_exhausted", "blocked", "error"}:
        return "Preparation needs attention: " + friendly(state)
    if state in {"queued", "awaiting_claim", "awaiting_worker", "backoff"}:
        return {
            "queued": "CV request queued",
            "awaiting_claim": "CV not yet tailored; waiting for AI worker",
            "awaiting_worker": "AI tailoring and verification in progress",
            "backoff": "Waiting to retry",
        }[state]
    if state == "completed" and not app.materials_version:
        return "Preparation result needs reconciliation; no registered CV"
    if app.id in nominated:
        if app.history_status == "unknown":
            return "Your input: confirm application history"
        if reason == "description_missing":
            return "Recovering full description"
        if reason is None:
            return "Eligible; waiting for preparation capacity"
        return "Private preparation authorised; " + friendly(reason)
    return friendly(state or "preparing")


def active_claim(queue, app_id):
    for raw, status in queue.repo.db.execute(
        "SELECT d.payload,d.status FROM bridge_dispatches d JOIN orchestration_requests q "
        "ON q.request_id=d.request_id WHERE json_extract(q.payload,'$.application_id')=? "
        "AND d.fence=(SELECT max(fence) FROM bridge_dispatches WHERE request_id=d.request_id) "
        "AND NOT EXISTS (SELECT 1 FROM orchestration_responses r "
        "WHERE r.request_id=d.request_id AND r.status='completed') "
        "AND NOT EXISTS (SELECT 1 FROM retired_native_reservations n "
        "WHERE n.orchestration_request_id=d.request_id)",
        (app_id,),
    ):
        dispatch = json.loads(raw)
        if (
            status in ACTIVE_STATES
            and dispatch.get("claim_nonce")
            and datetime.fromisoformat(dispatch["lease_expires_at"]) > datetime.now(UTC)
        ):
            return True
    return False


# These operations do not alter worker inputs or materials. Their own
# decision tokens, approval, submission and receipt checks still apply.
WORKER_INDEPENDENT_ACTIONS = {
    "prioritise",
    "priority",
    "revoke",
    "confirm_receipt",
    "review",
    "quality",
}
WORKER_MUTATIONS = (
    "correct_not_applied",
    "interest",
    "interested",
    "prepare",
    "decline",
    "not_applied",
    "already_applied",
    "history",
    "answer",
    "screening",
    "location",
    "employer_link",
    "recheck_employer",
    "approve",
    "execute",
)


def worker_blocked_actions(queue, app_id):
    return list(WORKER_MUTATIONS) if active_claim(queue, app_id) else []


def require_worker_action(queue, app_id, verb):
    if verb not in WORKER_INDEPENDENT_ACTIONS and active_claim(queue, app_id):
        raise QueueError(
            "A worker is currently processing this application; refresh after it completes"
        )


def existing_requests(queue):
    return {
        json.loads(raw)["application_id"]
        for (raw,) in queue.repo.db.execute(
            "SELECT payload FROM orchestration_requests WHERE json_extract(payload,'$.kind')='preparation'"
        )
    }


def current_review(queue, app_id):
    ordinary = preflight(queue, app_id)
    if not ordinary["blockers"]:
        return ordinary, False
    manual = preflight(queue, app_id, manual=True)
    # Use manual mode only for an actual unsupported automatic platform.
    if "manual_fallback_not_required" not in manual["blockers"]:
        return manual, True
    return ordinary, False


EARLY_CONTACT = {
    "cv",
    "first_name",
    "last_name",
    "full_name",
    "email",
    "phone",
    "linkedin",
    "github",
}


def answerable_fields(app, review):
    return [
        row
        for row in review["snapshot"]["fields"]
        if (row["type"] != "file" or row["category"] == "cover_letter")
        and (app.materials_version or row["category"] not in EARLY_CONTACT)
        and not re.search(r"marketing|newsletter|promotional", row["label"], re.I)
    ]


def recurring_field(row):
    return (
        RECURRING_FIELDS.get(normalise_label(row["label"]))
        if row["type"] in {"text", "textarea", "tel"}
        else None
    )


def missing_candidate_fields(app, review):
    return [
        row
        for row in answerable_fields(app, review)
        if row["requirement"] == "required"
        and row["type"] != "file"
        and (
            not row.get("value")
            or (row["type"] == "checkbox" and str(row["value"]).casefold() != "yes")
        )
    ]


def decision_status(queue, app, view, quality, state, reason, nominated):
    if active_claim(queue, app.id):
        return "system", "Worker owns this application; no action needed"
    if app.state == State.APPROVED:
        return "approved", "Approval recorded; sending is separate"
    history = effective_history(queue.repo, app, view["vacancy"])
    if app.history_status == "unknown" and history["outcome"] not in BLOCKING:
        return "candidate", "Confirm whether you applied before"
    if view.get("employer_availability") and (app.materials_version or app.id in nominated):
        try:
            review, _ = current_review(queue, app.id)
            count = len(missing_candidate_fields(app, review))
            location = (
                "candidate_location_and_working_constraints_unconfirmed" in review["blockers"]
            )
            if count or location:
                return "candidate", (
                    f"{count} required answers" if count else "Confirm working requirements"
                ) + ("; confirm working requirements" if count and location else "")
            if app.materials_version and not review["blockers"] and quality["outcome"] in PASSING:
                return "ready", "Ready for your approval"
        except (QueueError, OSError, ValueError, KeyError, TypeError):
            return "system", "Review data needs recovery"
    if app.materials_version and quality["outcome"] not in PASSING:
        return "system", "CV quality needs attention from the system"
    if not view.get("employer_availability"):
        if app.materials_version:
            return "system", (
                "CV prepared; employer form verification is only needed for application questions "
                "and the final application review"
            )
        return "system", processing_label(app, view, state, reason, nominated)
    if app.materials_version:
        return "system", "CV prepared; remaining checks pending"
    return "system", processing_label(app, view, state, reason, nominated)


def decision_token(queue, app, job):
    obs = latest_observation(queue.repo, app.id)
    history = effective_history(queue.repo, app, job)
    quality = quality_status(queue, app) if app.materials_version else {}
    return fingerprint(
        [
            app.model_dump(mode="json"),
            identity(app, job, history),
            fingerprint(job.description),
            obs.get("fingerprint") if obs else None,
            answers(queue.repo, app.id),
            quality.get("fingerprint"),
        ]
    )


def screening_suggestions(queue, settings, app, job, obs):
    """Only current, registered, evidence-checked drafts; never silently save one."""
    if not obs:
        return {}
    result = {}
    for raw, response in queue.repo.db.execute(
        "SELECT q.payload,r.payload FROM orchestration_requests q JOIN orchestration_responses r "
        "ON r.request_id=q.request_id WHERE json_extract(q.payload,'$.application_id')=? "
        "AND json_extract(q.payload,'$.kind')='screening' AND r.status='completed' ORDER BY r.rowid",
        (app.id,),
    ):
        try:
            request = OrchestrationRequest.model_validate_json(raw)
            envelope = OrchestrationResponse.model_validate_json(response)
            previous = request.payload.get("vacancy") or {}
            current = vacancy_payload(job)
            original = request.payload.get("questions") or []
            if (
                request.hiringcafe_id != job.hiringcafe_id
                or envelope.request_id != request.request_id
                or envelope.request_fingerprint != request.request_fingerprint
                or envelope.kind != "screening"
                or envelope.status != "completed"
                or request.payload.get("browser_fingerprint") != obs["fingerprint"]
                or {k: v for k, v in previous.items() if k != "hiringcafe_url"}
                != {k: v for k, v in current.items() if k != "hiringcafe_url"}
                or not original
                or any(question not in screening_questions(obs) for question in original)
                or request.payload.get("screening_evidence_version") != 1
            ):
                continue
            expected = screening_context(queue, settings, app, original, registered=True)
            if any(request.payload.get(k) != v for k, v in expected.items()):
                continue
            proposed = ScreeningResponse.model_validate(envelope.payload)
            validate_screening_result(request.payload, proposed)
            result.update(proposed.suggestions)
        except (ValueError, QueueError, KeyError, TypeError):
            continue
    return result


def form(csrf, app_id, token, action, label, *, extra="", cls="", confirm=""):
    attr = f' data-confirm="{esc(confirm)}"' if confirm else ""
    return (
        f'<form method="post" action="/action"{attr}>'
        f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
        f'<input type="hidden" name="id" value="{app_id}">'
        f'<input type="hidden" name="token" value="{esc(token)}">'
        f'<input type="hidden" name="action" value="{esc(action)}">{extra}'
        f'<button class="{esc(cls)}" type="submit">{esc(label)}</button></form>'
    )


def hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def page(title, body, nonce):
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{esc(title)} | AutoApply HQ</title><style nonce='{nonce}'>{CSS}</style></head><body>"
        "<header><div class='wrap head'><div><h1><a href='/'>AutoApply HQ</a></h1>"
        "<p>Your private application decision centre</p></div><span class='local'>Local only · No automatic submissions</span></div></header>"
        f"<main class='wrap'>{body}</main>"
        f"<script nonce='{nonce}'>document.addEventListener('submit', e=>{{let m=e.target.dataset.confirm;"
        "if(m&&!confirm(m))e.preventDefault();});"
        "const bars=[...document.querySelectorAll('[data-progress-id]')];"
        "async function refreshProgress(){if(document.hidden||!bars.length)return;"
        "try{const ids=bars.map(b=>b.dataset.progressId).join(',');"
        "const r=await fetch('/progress?ids='+encodeURIComponent(ids),{cache:'no-store'});if(!r.ok)return;"
        "const data=await r.json();for(const b of bars){const p=data[b.dataset.progressId];if(!p)continue;"
        "b.querySelector('progress').value=p.stage;const label=b.querySelector('[data-progress-label]');if(label.textContent!==p.label)label.textContent=p.label;"
        "b.querySelector('[data-progress-count]').textContent=p.stage+' / '+p.total+' checkpoints';"
        "b.querySelector('[data-progress-open]').hidden=!p.registered;}}catch(e){}}"
        "if(bars.length){setInterval(refreshProgress,5000);document.addEventListener('visibilitychange',refreshProgress);}"
        "</script></body></html>"
    )


def notice(message, bad=False):
    return (
        f'<div role="status" class="note {"error" if bad else "success"}">{esc(message)}</div>'
        if message
        else ""
    )


def cv_progress(queue, settings, app):
    """Read only metadata for the exact current application and dispatch."""
    from .cv_handoff import path, read_optional

    labels = [
        "Request queued",
        "AI context ready",
        "Tailoring plan ready",
        "Document and exports captured",
        "Final ATS and evidence review complete",
        "Response published",
        "CV registered and quality checked",
    ]
    stage, label = 0, "Waiting for preparation request"
    attention_reason = None
    status = preparation_states(
        queue.repo.db, datetime.now(UTC), {app.id}, confirm_worker_claim=True
    ).get(app.id)
    if not status and not app.materials_version:
        view = queue.view(app)
        allowed, nominated, _ = policy_context(queue, settings)
        reason = eligibility_reason(view, allowed, set(), latest_observation(queue.repo, app.id))
        label = processing_label(app, view, status, reason, nominated)
        if app.id not in nominated:
            label = friendly(reason) if reason else "Eligible; awaiting preparation scheduling"
    if status:
        stage, label = 1, "Waiting for AI worker"
    if status in {"awaiting_worker", "completed"}:
        label = "AI preparation in progress"
    for rid, did in queue.repo.db.execute(
        "SELECT q.request_id,d.id FROM orchestration_requests q "
        "JOIN bridge_dispatches d ON d.request_id=q.request_id "
        "WHERE json_extract(q.payload,'$.application_id')=? "
        "AND json_extract(q.payload,'$.kind')='preparation' "
        "ORDER BY q.rowid DESC,d.fence DESC LIMIT 1",
        (app.id,),
    ):
        if path(settings, did, "contexts").is_file():
            stage, label = 2, "AI context ready; awaiting tailoring"
        if path(settings, did, "plans").is_file():
            stage, label = 3, "Tailoring plan ready; editing and exporting"
        receipt = read_optional(path(settings, did, "receipts")) or {}
        if receipt.get("request_id") == rid and receipt.get("dispatch_id") == did:
            if receipt.get("status") in {"capture_ready", "published", "registered"}:
                stage, label = 4, "Document captured; checking ATS and evidence"
                if path(settings, did, "reviews").is_file():
                    stage, label = 5, "Final review staged; publishing"
            if receipt.get("status") in {"published", "registered"}:
                stage, label = 6, "Registering verified CV"
            if receipt.get("status") == "export_failed":
                label = "CV export needs attention"
                status = "blocked"
                attention_reason = "Export could not complete; saved edits are retained for a safe retry"
            if receipt.get("status") == "review_required":
                label = "Preparation needs attention"
                status = "review_required"
                attention_reason = {
                    "cv_context_changed": "CV source or evidence changed; revalidate preparation before retrying",
                    "lease_expired": "Worker lease expired; recover the exact saved work before retrying",
                    "fence_changed": "Worker assignment changed; reconcile the saved preparation",
                    "request_not_pending": "Request is no longer pending; reconcile the saved preparation",
                }.get(receipt.get("reason"))
    if app.materials_version:
        stage, label = 6, "CV registered; quality checks pending"
        quality = quality_status(queue, app)
        if quality["outcome"] in PASSING:
            stage, label = 7, "CV ready for review"
        elif quality["outcome"] != "not_assessed":
            label = (
                "CV registered; quality needs review: "
                + "; ".join(friendly(code) for code in quality.get("blockers", []))
                if quality.get("blockers")
                else "CV registered; quality needs review"
            )
    elif status == "completed":
        label = "Preparation result needs reconciliation; no registered CV"
    elif status in {
        "expired",
        "review_required",
        "retry_exhausted",
        "blocked",
        "error",
        "worker_unverified",
    }:
        label = "Preparation needs attention: " + (attention_reason or friendly(status))
    return {
        "stage": stage,
        "total": len(labels),
        "label": label,
        "registered": bool(app.materials_version),
        "ready": stage == len(labels),
    }


def progress_markup(app_id, progress):
    return (
        f'<div class="cv-progress" data-progress-id="{app_id}">'
        f'<p class="muted" data-progress-label aria-live="polite">{esc(progress["label"])}</p>'
        f'<progress aria-label="Verified CV preparation checkpoints" max="{progress["total"]}" value="{progress["stage"]}"></progress>'
        f"<small data-progress-count>{progress['stage']} / {progress['total']} checkpoints</small>"
        f'<a class="btn" data-progress-open href="/application/{app_id}"'
        + ("" if progress["registered"] else " hidden")
        + ">Open registered CV</a></div>"
    )


def runner_stale(health, now):
    try:
        stamp = datetime.fromisoformat(health["finished_at"])
        return stamp.tzinfo is None or (now - stamp).total_seconds() > 15 * 60
    except (KeyError, ValueError, TypeError, AttributeError):
        return True


def board(settings, csrf, query, message="", bad=False):
    tab = query.get("tab", ["today"])[0]
    if tab not in TABS:
        tab = "today"
    search = query.get("q", [""])[0][:150]
    age = query.get("age", ["fresh"])[0]
    if age not in {*LABELS, "all"}:
        age = "fresh"
    try:
        number = max(1, min(1000, int(query.get("page", ["1"])[0])))
    except ValueError:
        number = 1
    with open_queue(settings) as queue:
        now = datetime.now(UTC)
        queue.repo._history_view_evidence = prepared_evidence(queue.repo)
        views = queue.queue()
        prep = preparation_states(
            queue.repo.db, datetime.now(UTC), {v["application"].id for v in views}
        )
        allowed, nominated, policy_token = policy_context(queue, settings)
        existing = existing_requests(queue)
        rows = {key: [] for key in TABS}
        for view in views:
            app, job = view["application"], view["vacancy"]
            if protected(job):
                continue
            try:
                quality = (
                    quality_status(queue, app)
                    if app.materials_version
                    else {"outcome": "not_assessed"}
                )
            except (QueueError, OSError, ValueError, KeyError, TypeError):
                quality = {"outcome": "review_required"}
            historical = (
                app.state in STOP | SUBMISSION | {State.FAILED}
                or app.history_status == "previously_submitted"
                or job.availability == "closed"
            )
            state = prep.get(app.id)
            if historical:
                category = "history"
            elif app.materials_version:
                category = "review"
            elif app.id in nominated or state in {
                "queued",
                "awaiting_claim",
                "awaiting_worker",
                "backoff",
                "expired",
                "review_required",
                "retry_exhausted",
                "blocked",
                "error",
                "completed",
            }:
                category = "processing"
            else:
                category = "opportunities"
            reason = eligibility_reason(
                view, allowed, existing, latest_observation(queue.repo, app.id)
            )
            rows[category].append((app, job, view, quality, state, reason))
        decisions = {}
        for r in rows["review"] + rows["processing"]:
            app, job, view, quality, state, reason = r
            decisions[app.id] = decision_status(queue, app, view, quality, state, reason, nominated)
        rows["today"] = rows["review"] + rows["processing"]
        counts = {key: len(value) for key, value in rows.items()}
        actionable_count = sum(k in {"candidate", "ready"} for k, _ in decisions.values())
        counts["today"] = actionable_count
        health_path = settings.orchestration_directory / "health.json"
        health = read_json(health_path) if health_path.exists() else {}
        head = (
            "<div class='hero'><div><h2>Your applications, one place</h2>"
            "<p class='muted'>Review documents, choose opportunities and resolve only the missing information.</p></div>"
            "<a class='btn' href='/?"
            + esc(urlencode({"tab": tab, "q": search, "age": age}))
            + "'>Refresh</a></div>"
        )
        head += notice(message, bad)
        if tab == "today":
            totals = {
                key: sum(k == key for k, _ in decisions.values())
                for key in ("ready", "candidate", "system", "approved")
            }
            head += (
                "<div class='metrics'>"
                + "".join(
                    f"<div class='metric'><span>{label}</span><strong>{totals[key]}</strong></div>"
                    for key, label in (
                        ("ready", "Ready for approval"),
                        ("candidate", "Need your input"),
                        ("system", "Waiting for system"),
                        ("approved", "Approved"),
                    )
                )
                + "</div><p class='muted'>Your actions are first. System work is shown separately below; you do not need to repeat decisions.</p>"
            )
        else:
            head += (
                "<div class='metrics'>"
                + "".join(
                    f"<div class='metric'><span>{esc(TABS[k])}</span><strong>{counts[k]}</strong></div>"
                    for k in TABS
                )
                + "</div>"
            )
        if settings.dry_run or settings.environment == "development":
            head += "<p class='note'>Private preparation and approval are available. Live employer submission is disabled by the current safety settings.</p>"
        else:
            head += "<p class='note'>Controlled live mode: nothing is sent automatically. A current approval and a separate explicit submission action are required.</p>"
        if runner_stale(health, now):
            head += (
                "<p class='note'>The local processing runner has not reported a recent "
                "completed cycle. Preparation may be delayed. Existing requests are preserved; "
                "do not queue them again.</p>"
            )
        head += (
            "<p class='muted'>Runner: "
            + esc(health.get("status", "unknown"))
            + " · Last completed cycle: "
            + esc(health.get("finished_at", "not verified"))
            + "</p>"
        )
        head += (
            "<nav aria-label='Application views'>"
            + "".join(
                f'<a class="{"active" if tab == k else ""}" href="/?{esc(urlencode({"tab": k}))}">{esc(v)} ({counts[k]})</a>'
                for k, v in TABS.items()
            )
            + "</nav>"
        )
        if tab == "opportunities":
            age_counts = {k: sum(job_bucket(r[1], now) == k for r in rows[tab]) for k in LABELS}
            head += (
                "<div class='toolbar' aria-label='Posting age'>"
                + "".join(
                    f'<a class="btn {"primary" if age == k else ""}" href="/?{esc(urlencode({"tab": tab, "age": k, "q": search}))}">{esc(label)} ({age_counts.get(k, len(rows[tab]))})</a>'
                    for k, label in (LABELS | {"all": "All opportunities"}).items()
                )
                + "</div><p class='muted'>Fresh postings have first priority. Older and unverified records remain accessible. Prepared CVs never expire from the review view because of posting age.</p>"
            )
        head += (
            f'<form class="toolbar" method="get" action="/">{hidden("tab", tab)}{hidden("age", age)}'
            f'<label class="sr" for="q">Search employer or role</label><input id="q" name="q" value="{esc(search)}" placeholder="Search employer, role or application ID">'
            "<button>Search</button></form>"
        )
        selected = [
            r
            for r in rows[tab]
            if (tab != "opportunities" or age == "all" or job_bucket(r[1], now) == age)
            and search.casefold() in f"{r[1].employer} {r[1].title} {r[0].id}".casefold()
        ]
        selected.sort(
            key=lambda r: (
                (
                    {"ready": 0, "candidate": 1, "system": 2, "approved": 3}[decisions[r[0].id][0]]
                    if tab == "today"
                    else freshness_rank(r[1], now)
                    if tab == "opportunities"
                    else 0
                ),
                -(r[0].manual_priority or 0),
                -(r[2]["effective_score"] if r[2]["effective_score"] is not None else -1),
                r[0].id,
            )
        )
        body = []
        if not selected:
            body.append(
                "<div class='panel'>Nothing in this view yet. Choose another posting-age filter or refresh after the worker runs.</div>"
            )
        for app, job, view, quality, state, reason in selected[(number - 1) * 20 : number * 20]:
            score = view["effective_score"]
            issues = [friendly(x) for x in view["issues"]]
            if reason and reason not in {
                "eligibility_unverified",
                "inactive",
                "materials_or_preparation_exists",
            }:
                issues.append(friendly(reason))
            if tab == "today":
                kind, label = decisions[app.id]
                status = (
                    {
                        "ready": "Your approval",
                        "candidate": "Your input",
                        "system": "System work",
                        "approved": "Approved",
                    }[kind]
                    + ": "
                    + label
                )
            elif tab == "review":
                status = (
                    "Approval recorded"
                    if app.state == State.APPROVED
                    else (
                        "CV ready to inspect"
                        if quality["outcome"] in PASSING
                        else "CV quality needs attention"
                    )
                )
                if quality["outcome"] in PASSING and app.state != State.APPROVED:
                    kind, label = decisions[app.id]
                    status = "Ready for approval" if kind == "ready" else label
            elif tab == "processing":
                status = processing_label(app, view, state, reason, nominated)
            elif tab == "history":
                status = (
                    "Previously applied"
                    if app.history_status == "previously_submitted"
                    else friendly(app.state.value)
                )
            else:
                status = (
                    "Eligible for CV preparation"
                    if reason is None
                    else "Prioritised for checks"
                    if app.manual_priority == 100
                    else "Checks outstanding"
                )
            details = f"{salary(job)} · {job.location or 'Location unverified'} · {job.working_arrangement or 'Arrangement unknown'}"
            quick = ""
            if (
                tab == "opportunities"
                and app.state in EDITABLE
                and app.state != State.APPROVED
                and job.availability != "closed"
                and not active_claim(queue, app.id)
                and app.history_status not in {"previously_submitted", "submission_unverified"}
            ):
                token = decision_token(queue, app, job)
                if (
                    policy_token
                    and app.id not in nominated
                    and reason != "materials_or_preparation_exists"
                ):
                    quick += form(
                        csrf,
                        app.id,
                        token,
                        "interest",
                        "Confirm & prepare CV" if score is not None else "Interested",
                        extra=hidden("policy", policy_token) + hidden("return_tab", "processing"),
                        cls="primary",
                        confirm=INTEREST_CONFIRM,
                    )
                elif (
                    not policy_token
                    and app.id not in nominated
                    and app.manual_priority != 100
                    and reason != "materials_or_preparation_exists"
                ):
                    quick += form(
                        csrf,
                        app.id,
                        token,
                        "prioritise",
                        "Prioritise only",
                        extra=hidden("return_tab", "opportunities") + hidden("return_age", age),
                    )
                quick += form(
                    csrf,
                    app.id,
                    token,
                    "decline",
                    "Decline",
                    extra=hidden("return_tab", "opportunities") + hidden("return_age", age),
                    cls="danger",
                    confirm="Decline this vacancy and stop further preparation? Existing records are kept.",
                )
            body.append(
                f'<article class="job"><div><span class="tag">{esc(status)}</span> <small>#{app.id}</small>'
                f'<h3>{esc(job.title)}</h3><p>{esc(job.employer)}</p><p class="muted">{esc(details)}</p>'
                f'<p class="muted">{esc(LABELS[job_bucket(job, now)])} · Posted {esc(posted_label(job.posted_at, now))}</p>'
                + (
                    f'<p class="muted">{esc("; ".join(dict.fromkeys(issues[:3])))}</p>'
                    if issues and tab != "history"
                    else ""
                )
                + f'<div class="actions"><a class="btn primary" href="/application/{app.id}">'
                + (
                    "Review CV & answers"
                    if tab in {"review", "today"} and app.materials_version
                    else "Provide input"
                    if tab == "today" and decisions[app.id][0] == "candidate"
                    else "View progress"
                    if tab == "today"
                    else "Review opportunity"
                    if tab == "opportunities"
                    else "View progress"
                    if tab == "processing"
                    else "View details"
                )
                + "</a>"
                + (
                    f'<a class="btn" href="/cv/{app.id}/{app.materials_version}" target="_blank" rel="noopener">View CV PDF</a>'
                    if app.materials_version
                    else link(job.hiringcafe_url, "Vacancy")
                )
                + quick
                + "</div>"
                + (
                    progress_markup(app.id, cv_progress(queue, settings, app))
                    if tab in {"processing", "today", "review"}
                    and (not app.materials_version or quality["outcome"] not in PASSING)
                    else ""
                )
                + "</div>"
                + f'<div class="fit">{esc(f"{score / 10:g}/10" if score is not None else "Pending")}<small>Recorded fit · may be provisional</small></div></article>'
            )
        pages = max(1, (len(selected) + 19) // 20)
        body.append(
            f"<div class='pager'><span>Page {number} of {pages} · {len(selected)} results</span>"
            + (
                f'<a href="/?{esc(urlencode({"tab": tab, "q": search, "age": age, "page": number - 1}))}">Previous</a>'
                if number > 1
                else ""
            )
            + (
                f'<a href="/?{esc(urlencode({"tab": tab, "q": search, "age": age, "page": number + 1}))}">Next</a>'
                if number < pages
                else ""
            )
            + "</div>"
        )
        return head + "".join(body)


def input_field(row, suggestion, csrf, app_id, token, *, editable=True):
    label = row["label"]
    value = row.get("value") or ""
    out = (
        f'<div class="field"><label>{esc(label)} <small>({esc(row["requirement"])})</small></label>'
    )
    if row["type"] == "file":
        return (
            out
            + (
                "<p class='muted'>Verified tailored PDF attachment available</p>"
                if value
                else "<p class='muted'>Attachment requires review</p>"
            )
            + "</div>"
        )
    if value:
        provenance = row.get("answer_provenance", {})
        out += f'<div class="value">{esc(value)}</div><small>{esc("Saved recurring fact" if provenance.get("scope") == "recurring" else "Proposed application value")}</small>'
    if not editable:
        return out + ("<p>Not filled</p>" if not value else "") + "</div>"
    if suggestion and not value:
        out += "<p class='note'>AI draft below. Review or edit it before saving.</p>"
    if row["requirement"] == "optional" and re.search(
        r"marketing|newsletter|promotional", label, re.I
    ):
        return out + "<p class='muted'>Optional marketing consent is left blank.</p></div>"
    selected = value or suggestion or ""
    choices = row.get("choices") or (["Yes", "No"] if row["type"] in {"checkbox", "radio"} else [])
    if choices:
        control = (
            '<select name="value" required aria-label="'
            + esc(label)
            + '"><option value="">Choose an answer</option>'
            + "".join(
                f'<option value="{esc(c)}"{" selected" if c == selected else ""}>{esc(c)}</option>'
                for c in choices
            )
            + "</select>"
        )
    elif row["type"] in {"textarea"} or suggestion:
        control = f'<textarea name="value" maxlength="2000" required aria-label="{esc(label)}">{esc(selected)}</textarea>'
    else:
        control = f'<input name="value" maxlength="2000" required value="{esc(selected)}" aria-label="{esc(label)}">'
    remember = normalise_label(label) in RECURRING_FIELDS and row["type"] in {
        "text",
        "textarea",
        "tel",
    }
    if remember:
        control += '<label class="remember"><input type="checkbox" name="remember" value="yes"> Remember for future matching applications</label>'
    if (
        row["category"]
        in {"cv", "first_name", "last_name", "full_name", "email", "phone", "linkedin", "github"}
        and value
    ):
        return out + "</div>"
    out += form(
        csrf, app_id, token, "answer", "Save answer", extra=hidden("field", row["id"]) + control
    )
    return out + "</div>"


def detail(settings, csrf, app_id, message="", bad=False):
    with open_queue(settings) as queue:
        app = queue.repo.get(app_id)
        view = queue.view(app)
        job = view["vacancy"]
        if protected(job):
            raise QueueError("This application is protected or unavailable")
        history = effective_history(queue.repo, app, job)
        token = decision_token(queue, app, job)
        observation = latest_observation(queue.repo, app.id)
        busy = active_claim(queue, app.id)
        allowed, nominated, policy_token = policy_context(queue, settings)
        reason = eligibility_reason(view, allowed, existing_requests(queue), observation)
        preparation = preparation_states(queue.repo.db, datetime.now(UTC), {app.id}).get(app.id)
        editable = (
            app.state in EDITABLE
            and not busy
            and job.availability != "closed"
            and app.history_status not in {"previously_submitted", "submission_unverified"}
        )
        score = view["effective_score"]
        body = (
            f'<p><a href="/?tab={"today" if app.materials_version or app.id in nominated else "opportunities"}">← Back to workspace</a></p>'
            + notice(message, bad)
        )
        body += f'<div class="hero"><div><h2>{esc(job.title)}</h2><p>{esc(job.employer)} · #{app.id}</p><p class="muted">{esc(salary(job))} · {esc(job.location)} · {esc(job.working_arrangement)}</p></div><div class="fit">{esc(f"{score / 10:g}/10" if score is not None else "Assessment pending")}<small>Recorded fit</small></div></div>'
        body += "<div class='section'><div class='stack'>"
        body += (
            "<section class='panel'><h3>Opportunity</h3><div class='actions'>"
            + link(job.hiringcafe_url, "Open job listing")
            + link((view.get("employer_availability") or {}).get("destination"), "Employer form")
            + "</div>"
        )
        body += f'<p class="muted">Posted: {esc(posted_label(job.posted_at))} · {esc(LABELS[job_bucket(job)])} · Availability: {esc(job.availability)}</p>'
        registered = queue.repo.db.execute(
            "SELECT min(recorded_at) FROM application_events WHERE application_id=? AND action='materials_registered'",
            (app.id,),
        ).fetchone()[0]
        sent = queue.repo.db.execute(
            "SELECT min(action_at) FROM submission_attempts WHERE application_id=? AND state='confirmed_submitted'",
            (app.id,),
        ).fetchone()[0]
        body += "<details><summary>Application timeline</summary><dl>"
        for label, stamp in (
            ("Posted", job.posted_at),
            ("First discovered", job.discovered_at),
            ("First CV registered", registered),
            ("Confirmed submission action", sent),
        ):
            body += f"<dt>{esc(label)}</dt><dd>{esc(str(stamp) if stamp else 'Not recorded')}</dd>"
        body += "</dl></details>"
        body += f'<details{"" if app.materials_version else " open"}><summary>Job description</summary><div class="description">{esc(job.description or "Full description not recovered yet.")}</div></details>'
        gaps = (
            (view["assessment"].skills_gaps if view.get("assessment") else None)
            or job.skills_gaps
            or []
        )
        if gaps:
            body += (
                "<details><summary>Skills gaps and assessment caveats</summary><ul>"
                + "".join(f"<li>{esc(x)}</li>" for x in gaps)
                + "</ul></details>"
            )
        body += "</section>"
        if app.materials_version or app.id in nominated or preparation:
            body += (
                "<section class='panel'><h3>Live CV preparation</h3>"
                + progress_markup(app.id, cv_progress(queue, settings, app))
                + "</section>"
            )
        if app.materials_version:
            quality = quality_status(queue, app)
            _, response = load_materials(queue.repo, app.id, app.materials_version)
            ats = quality.get("ats") or {}
            body += f'<section class="panel"><h3>Tailored CV · Version {app.materials_version}</h3><p><span class="tag">{esc(friendly(quality["outcome"]))}</span></p><div class="actions">'
            if isinstance(response, NativeHostedResponse):
                body += link(
                    response.native_document.copy_identity.document_url,
                    "Open Google Docs",
                    "btn primary",
                )
                body += f'<a class="btn" href="/cv/{app.id}/{app.materials_version}" target="_blank" rel="noopener">View PDF</a>'
            body += "</div>"
            if ats:
                body += f'<div class="scorepair"><div><small>Original ATS</small><br><b>{esc((ats.get("initial") or {}).get("structure_score"))}</b>/100</div><div>→</div><div><small>Tailored ATS</small><br><b>{esc((ats.get("final") or {}).get("structure_score"))}</b>/100</div></div>'
                body += f'<p class="muted">Keyword coverage: {esc((ats.get("final") or {}).get("keyword_match_rate"))}% · ATS scores are advisory.</p>'
            warnings = quality.get("blockers", []) + quality.get("warnings", [])
            if quality["outcome"] == "needs_review" and "evidence_review_required" in warnings:
                body += "<p class='note'>Automatic CV evidence verification is outstanding. You can preview this draft, but the preparation worker must finish its checks before application approval. You do not need to perform the evidence audit yourself.</p>"
            if warnings:
                body += (
                    "<details><summary>Quality checks and warnings</summary><ul>"
                    + "".join(f"<li>{esc(friendly(x))}</li>" for x in warnings)
                    + "</ul></details>"
                )
            body += f'<details><summary>Read exact CV text</summary><div class="description">{esc(response.cv_content)}</div></details></section>'
        body += "</div><div class='stack'><section class='panel'><h3>Your decision</h3>"
        if busy:
            body += "<p class='note'>An active worker owns this application. Review only until its lease completes.</p>"
        if job.availability == "closed":
            body += "<p class='note'>This vacancy is closed. Existing documents and history are preserved.</p>"
        elif app.state in STOP | SUBMISSION or app.history_status in {
            "previously_submitted",
            "submission_unverified",
        }:
            body += f'<p class="note">{esc(friendly(app.state.value))} · {esc(friendly(app.history_status))}. Existing outcome retained; no new action.</p>'
        else:
            body += f'<p class="muted">History: {esc(friendly(app.history_status))}</p>'
            if (
                app.history_status == "unknown"
                and history["outcome"] not in BLOCKING
                and editable
                and job.availability != "closed"
            ):
                body += (
                    "<p>Have you previously applied to this exact vacancy?</p><div class='actions'>"
                )
                for action, label, conf in [
                    (
                        "not_applied",
                        "No, never applied",
                        "Confirm you have never applied to this exact vacancy.",
                    ),
                    (
                        "already_applied",
                        "Yes, already applied",
                        "Confirm you previously applied to this exact vacancy.",
                    ),
                ]:
                    body += form(
                        csrf,
                        app.id,
                        token,
                        action,
                        label,
                        extra=hidden("history", fingerprint(identity(app, job, history))),
                        confirm=conf,
                    )
                body += "</div>"
            elif history["outcome"] in BLOCKING:
                body += "<p class='note'>Existing or ambiguous historical evidence must be reconciled before preparing this job.</p>"
            if view["issues"]:
                body += (
                    "<ul>"
                    + "".join(f"<li>{esc(friendly(x))}</li>" for x in view["issues"])
                    + "</ul>"
                )
            if not app.materials_version and editable:
                if app.id in nominated:
                    body += "<p class='note success'>Private preparation authorised for this vacancy. No submission authorised.</p>"
                    body += f"<p><b>{esc(processing_label(app, view, preparation, reason, nominated))}</b></p>"
                    if reason and reason != "materials_or_preparation_exists":
                        body += f"<p>{esc(friendly(reason))}</p>"
                    body += "<p class='muted'>A reserved Google Docs copy is not a finished CV. When tailoring, ATS and evidence checks are registered, the application appears in Review CVs. Refresh to see the latest verified step.</p>"
                elif (
                    policy_token
                    and app.id not in nominated
                    and reason != "materials_or_preparation_exists"
                ):
                    if app.manual_priority == 100:
                        body += "<p class='note'>Your earlier interest saved priority only. Confirm private preparation once using the updated button.</p>"
                    body += form(
                        csrf,
                        app.id,
                        token,
                        "interest",
                        "Confirm & prepare CV"
                        if score is not None
                        else "Interested: authorise CV preparation",
                        extra=hidden("policy", policy_token),
                        cls="primary",
                        confirm=INTEREST_CONFIRM,
                    )
                elif reason is None:
                    body += form(
                        csrf,
                        app.id,
                        token,
                        "prepare",
                        "Approve CV preparation",
                        cls="primary",
                        confirm="Queue private CV preparation for this vacancy? This does not submit an application.",
                    )
                elif reason != "materials_or_preparation_exists":
                    body += f'<p class="note">{esc(friendly(reason or "Checks outstanding"))}. No CV request until these checks pass.</p>'
                    if app.manual_priority == 100:
                        body += "<p class='note success'>Interest saved. This vacancy has been prioritised within its posting-age group.</p>"
                    else:
                        body += form(
                            csrf,
                            app.id,
                            token,
                            "prioritise",
                            "Interested: prioritise checks",
                            cls="primary",
                        )
                else:
                    body += "<p class='note'>A preparation request already exists. No duplicate will be created.</p>"
            if editable and app.state != State.APPROVED:
                body += (
                    "<div class='actions'>"
                    + form(
                        csrf,
                        app.id,
                        token,
                        "decline",
                        "Decline vacancy",
                        cls="danger",
                        confirm="Decline this vacancy and stop further preparation? Existing records and CVs are kept.",
                    )
                    + "</div>"
                )
            if editable and app.state == State.APPROVED:
                body += (
                    "<div class='actions'>"
                    + form(
                        csrf,
                        app.id,
                        token,
                        "revoke",
                        "Revoke approval",
                        cls="danger",
                        confirm="Revoke the current approval?",
                    )
                    + "</div>"
                )
        body += "</section>"
        if editable and (app.materials_version or app.id in nominated):
            if not app.materials_version and not view.get("employer_availability"):
                body += "<section class='panel'><h3>Application questions</h3><p class='note'>CV preparation uses the opportunity details and does not wait for employer verification. Form questions appear after a separate employer form check.</p>"
                record = candidate_status(settings.orchestration_directory, app.id)
                status = record.get("status")
                if status in {"pending", "checking"}:
                    body += "<p>Your employer link is queued for read-only verification by the local runner. No submission will occur.</p>"
                elif status == "verified_handoff_staged":
                    body += "<p>Employer link verified. Waiting for the runner to register the form questions.</p>"
                elif (
                    settings.orchestration_directory / "destinations" / f"{app.id}.json"
                ).is_file():
                    destination = read_json(
                        settings.orchestration_directory / "destinations" / f"{app.id}.json"
                    )
                    body += "<p>Employer destination recovered. The form is not yet verified. Workday may require sign-in and additional steps in your browser.</p>"
                    body += link(destination.get("url"), "Open employer application")
                else:
                    if status:
                        body += f"<p class='note'>Previous link check: {esc(friendly(status))}. A corrected public link may be provided.</p>"
                    body += "<p>Optional: verify the employer form when you need application questions after CV preparation. Open the HiringCafe listing, choose <b>Apply directly on the employer's site</b>, then copy the employer page address here. This check does not submit your application or block CV preparation.</p>"
                    if job.hiringcafe_url:
                        body += link(job.hiringcafe_url, "Open HiringCafe listing")
                    if (
                        not job.canonical_application_url
                        and not (
                            settings.orchestration_directory / "destinations" / f"{app.id}.json"
                        ).exists()
                    ):
                        body += form(
                            csrf,
                            app.id,
                            token,
                            "employer_link",
                            "Verify employer link",
                            extra='<label>Employer application URL<input name="value" type="url" maxlength="2000" required placeholder="https://..."></label>',
                            cls="primary",
                        )
                body += "</section>"
        if editable and (
            app.materials_version or (app.id in nominated and view.get("employer_availability"))
        ):
            review, manual = current_review(queue, app.id)
            fields = (
                review["snapshot"]["fields"]
                if app.materials_version
                else answerable_fields(app, review)
            )
            suggestions = screening_suggestions(queue, settings, app, job, observation)
            body += "<section class='panel'><h3>Application questions</h3><p class='muted'>Review saved values and answer missing questions. Nothing is sent to the employer.</p>"
            fields_editable = app.state != State.APPROVED and bool(
                view.get("employer_availability")
            )
            if not fields_editable:
                body += "<p>Revoke approval or wait for fresh employer form verification before editing.</p>"
            if (
                fields_editable
                and "candidate_location_and_working_constraints_unconfirmed" in review["blockers"]
            ):
                body += form(
                    csrf,
                    app.id,
                    token,
                    "location",
                    "Confirm this role's working requirements",
                    confirm="Confirm you can meet this specific vacancy's location and working requirements.",
                )
            if not fields:
                body += "<p class='note'>No verified employer form is available yet.</p>"
            required = [row for row in fields if row["requirement"] == "required"]
            other = [row for row in fields if row["requirement"] != "required"]
            missing = sum(
                not row.get("value")
                or (row["type"] == "checkbox" and str(row["value"]).casefold() != "yes")
                for row in required
            )
            if fields:
                body += f"<p><b>{len(required) - missing} of {len(required)} required fields complete.</b> Optional questions do not block progression.</p>"
            for row in sorted(required, key=lambda f: bool(f.get("value"))):
                body += input_field(
                    row, suggestions.get(row["id"]), csrf, app.id, token, editable=fields_editable
                )
            if other:
                body += "<details><summary>Optional and unconfirmed-requirement questions</summary>"
                for row in other:
                    body += input_field(
                        row,
                        suggestions.get(row["id"]),
                        csrf,
                        app.id,
                        token,
                        editable=fields_editable,
                    )
                body += "</details>"
            if not app.materials_version:
                body += "<p class='muted'>Contact information and CV attachments will be mapped from the registered CV. Answers saved here remain private and will be included in final review.</p></section>"
            else:
                body += "</section><section class='panel'><h3>Final application approval</h3>"
            if not app.materials_version:
                body += "<section class='panel'><h3>Final application approval</h3><p>Not available until the tailored CV is registered and checked.</p>"
            elif review["blockers"]:
                labels = {f["id"]: f["label"] for f in fields}
                body += "<p class='note'>Resolve these checks before approval.</p><ul>"
                for code in review["blockers"]:
                    prefix, sep, field = code.partition(":")
                    body += f"<li>{esc(friendly(prefix) + ((': ' + labels.get(field, field)) if sep else ''))}</li>"
                body += "</ul>"
            elif review["approval_current"]:
                body += "<p class='note success'>Exact application approval recorded. Sending is a separate action.</p>"
                if live_enabled(settings):
                    body += form(
                        csrf,
                        app.id,
                        token,
                        "execute",
                        "Start manual application" if manual else "Submit approved application",
                        extra=hidden("review", review["fingerprint"])
                        + hidden("manual", "yes" if manual else "no"),
                        cls="primary",
                        confirm="Proceed with this exact approved application? This may send your CV and confirmed answers to the employer.",
                    )
            else:
                body += f"<p>Approve the exact tailored PDF (CV version {app.materials_version}) and reviewed answers above. Route: {'candidate-operated manual form' if manual else 'supported automatic form'}.</p>"
                body += form(
                    csrf,
                    app.id,
                    token,
                    "approve",
                    "Approve application",
                    extra=hidden("review", review["fingerprint"])
                    + hidden("manual", "yes" if manual else "no"),
                    cls="primary",
                    confirm="Approve this exact application and tailored PDF? Approval is separate from sending it.",
                )
            if not live_enabled(settings):
                body += "<p class='muted'>Live submission is disabled by the current dry-run/development settings.</p>"
            body += "</section>"
        if app.state in {State.SUBMITTING, State.UNVERIFIED} and not busy:
            pending = [
                a
                for a in attempts(queue.repo, app.id)
                if a["state"] in {"submission_in_progress", "submission_unverified"}
            ]
            if len(pending) == 1:
                item = pending[0]
                body += "<section class='panel'><h3>Submission outcome</h3><p class='note'>An existing attempt must be reconciled. Do not submit again.</p>"
                if item["action_at"]:
                    body += form(
                        csrf,
                        app.id,
                        token,
                        "confirm_receipt",
                        "Mark applied",
                        extra=hidden("attempt", item["attempt_id"])
                        + hidden("confirmation", "candidate_submission")
                        + hidden("confirmed", "yes"),
                        confirm="Confirm you submitted this application on the employer website.",
                    )
                body += "</section>"
        body += "</div></div>"
        return body


def live_enabled(settings):
    return not settings.dry_run and settings.environment != "development"


def after_answer(queue, app_id, message):
    app = queue.repo.get(app_id)
    if not app.materials_version:
        return message + " CV preparation continues automatically."
    try:
        review, _ = current_review(queue, app_id)
        if quality_status(queue, app)["outcome"] in PASSING and advance_to_review(
            queue, app_id, checked=review
        ):
            return message + " All required checks complete. Ready for final approval."
        if review.get("blockers") is not None and not missing_candidate_fields(app, review):
            return (
                message + " Required questions complete; remaining system checks are listed below."
            )
    except (QueueError, OSError, ValueError, KeyError, TypeError):
        pass
    return message


def wake_after_action(settings, app_id):
    # Reuse the sole runner's existing inbox signal after durable mutations.
    with suppress(OSError):
        safe_write(
            settings.orchestration_directory
            / "worker-bridge-wake"
            / f"candidate-action-{app_id}.json",
            {
                "kind": "candidate_action",
                "application_id": app_id,
                "at": datetime.now(UTC).isoformat(),
            },
        )


def action(settings, values):
    message = perform_action(settings, values)
    wake_after_action(settings, int(values["id"]))
    return message


def perform_action(settings, values):
    app_id = int(values["id"])
    verb = values["action"]
    with writable_queue(settings) as queue:
        app = queue.repo.get(app_id)
        view = queue.view(app)
        job = view["vacancy"]
        if protected(job):
            raise QueueError("This application is protected or unavailable")
        require_worker_action(queue, app_id, verb)
        if not equal_token(values["token"], decision_token(queue, app, job)):
            raise QueueError(
                "Application details changed. Review the current version and try again."
            )
        reference = "Explicit candidate action in local AutoApply HQ"
        if verb == "correct_not_applied":
            from .application_history import mark_not_applied

            if values.get("confirmed") != "yes":
                raise QueueError("Confirm that you did not actually apply to this vacancy")

            def validate_correction():
                require_worker_action(queue, app_id, verb)
                if not equal_token(
                    values["token"], decision_token(queue, queue.repo.get(app_id), job)
                ):
                    raise QueueError("Application changed; refresh before correcting it")

            return mark_not_applied(
                queue, app_id, values.get("reason"), validate=validate_correction
            )
        if verb == "confirm_receipt":
            if app.state not in {State.SUBMITTING, State.UNVERIFIED}:
                raise QueueError("No unresolved submission attempt")
            item = next(
                (
                    a
                    for a in attempts(queue.repo, app_id)
                    if a["attempt_id"] == values.get("attempt")
                    and a["state"] in {"submission_in_progress", "submission_unverified"}
                ),
                None,
            )
            candidate_submission = values.get("confirmation") == "candidate_submission"
            if candidate_submission and values.get("confirmed") != "yes":
                raise QueueError("Confirm that you submitted this application")
            receipt = (
                "Candidate confirms submitting this application on the employer website"
                if candidate_submission else values.get("value", "").strip()
            )
            if not item or not item["action_at"] or not receipt or len(receipt) > 500:
                raise QueueError("Actual employer confirmation for this attempt is required")
            result = finish(
                queue,
                app_id,
                item["attempt_id"],
                Confirmation(
                    kind="candidate_submission" if candidate_submission else "employer_reference",
                    reference=receipt, observed_at=datetime.now(UTC)
                ),
                recovery=True,
            )
            return "Applied. Submission recorded." if candidate_submission else (
                "Recorded candidate-confirmed employer receipt: " + friendly(result["state"])
            )
        if job.availability == "closed":
            raise QueueError("This vacancy is closed. Existing records are retained.")
        if app.state not in EDITABLE or app.history_status in {
            "previously_submitted",
            "submission_unverified",
        }:
            raise QueueError("This application cannot be changed from the dashboard")
        if verb in {"not_applied", "already_applied"}:
            apply_decisions(
                queue,
                {
                    "version": 1,
                    "decisions": [
                        {
                            "application_id": app_id,
                            "decision_fingerprint": values["history"],
                            "decision": verb,
                        }
                    ],
                },
                candidate_reference=reference,
                commit=True,
            )
            return "Application history saved. No employer submission authorised."
        if verb == "interest":
            if app.materials_version or app.state == State.APPROVED:
                raise QueueError("Review existing materials instead")
            if active_claim(queue, app_id):
                raise QueueError("Wait for the existing worker to finish")
            authorise_interest(
                queue, settings, app_id, reference, expected_policy=values.get("policy")
            )
            safe_write(
                settings.orchestration_directory
                / "worker-bridge-wake"
                / f"candidate-interest-{app_id}.json",
                {
                    "kind": "candidate_interest",
                    "application_id": app_id,
                    "at": datetime.now(UTC).isoformat(),
                },
            )
            return f"Interest saved for {job.employer} - {job.title}. Private preparation authorised after checks; no submission authorised."
        if verb == "employer_link":
            if app.state == State.APPROVED:
                raise QueueError("Revoke approval before changing application details")
            stage_candidate(queue, settings, app.id, values.get("value", "").strip())
            return "Employer link queued for local read-only verification. No application sent."
        if verb == "recheck_employer":
            from .destination_recovery import stage_recheck

            if app.state == State.APPROVED:
                raise QueueError("Revoke approval before requesting new employer verification")
            return stage_recheck(queue, settings, app.id)
        if verb == "prioritise":
            if app.materials_version or app.state == State.APPROVED or job.availability == "closed":
                raise QueueError("Review existing materials instead")
            queue.manual_override(app_id, "manual_priority", 100, reference)
            return f"Interest saved for {job.employer} - {job.title}. Prioritised within its posting-age group; eligibility checks still apply."
        if verb == "prepare":
            reason = eligibility_reason(
                view,
                policy_ids(queue, settings),
                existing_requests(queue),
                latest_observation(queue.repo, app_id),
            )
            if reason:
                raise QueueError(friendly(reason))
            result = prepare(settings, app_id)
            return (
                "Private CV preparation "
                + friendly(result["status"])
                + ". No submission authorised."
            )
        if verb == "decline":
            if app.state == State.APPROVED:
                raise QueueError("Revoke the recorded approval before declining")
            queue.transition(app_id, app.state, State.WITHDRAWN, reference=reference)
            return (
                f"Declined {job.employer} - {job.title}. Existing materials and history retained."
            )
        if verb == "revoke":
            if app.state != State.APPROVED:
                raise QueueError("No current approved application")
            if not invalidate(queue, app_id)["invalidated"]:
                raise QueueError("No current snapshot approval to revoke")
            return "Approval revoked."
        if not app.materials_version:
            if (
                verb not in {"answer", "location"}
                or app_id not in policy_context(queue, settings)[1]
            ):
                raise QueueError("CV materials are not registered")
            if not view.get("employer_availability"):
                raise QueueError("Employer form is not verified yet")
        if app.state == State.APPROVED and verb not in {"approve", "execute", "answer"}:
            raise QueueError("Revoke approval before changing the approved answers")
        review, manual = current_review(queue, app_id)
        if verb in {"location", "answer"} and not view.get("employer_availability"):
            raise QueueError("Refresh the employer form before saving answers")
        if verb == "location":
            record_answer(
                queue.repo,
                app_id,
                ScreeningAnswer(
                    question_id="location_fit",
                    value="confirmed",
                    source=reference,
                    category="location",
                ),
            )
            return after_answer(queue, app_id, "Location confirmation saved for this vacancy.")
        if verb == "answer":
            row = next(
                (r for r in answerable_fields(app, review) if r["id"] == values.get("field")), None
            )
            value = values.get("value", "").strip()
            if (
                not row
                or row["type"] == "file"
                or not value
                or len(value) > 2000
                or re.search(r"marketing|newsletter|promotional", row["label"], re.I)
                or not answer_valid(row, value)
            ):
                raise QueueError("Choose a valid answer for the exact current employer question")
            label = normalise_label(row["label"])
            recurring = recurring_field(row)
            remember = values.get("remember") == "yes"
            if remember and not recurring:
                raise QueueError("This answer cannot be saved as a recurring fact")
            category = (
                REUSABLE[recurring]
                if recurring
                else (
                    "salary"
                    if "salary" in label
                    else "declaration"
                    if row["type"] == "checkbox" or "consent" in label
                    else "other"
                )
            )

            def revalidate(current_app):
                fresh_view = queue.view(current_app)
                fresh_job = fresh_view["vacancy"]
                require_worker_action(queue, app_id, "answer")
                if (
                    protected(fresh_job)
                    or current_app.state not in EDITABLE
                    or current_app.history_status
                    in {"previously_submitted", "submission_unverified"}
                    or not equal_token(
                        values["token"], decision_token(queue, current_app, fresh_job)
                    )
                ):
                    raise QueueError(
                        "Application details changed. Review the current version and try again."
                    )
                if (
                    not current_app.materials_version
                    and app_id not in policy_context(queue, settings)[1]
                ):
                    raise QueueError("CV materials are not registered")
                if not fresh_view.get("employer_availability"):
                    raise QueueError("Refresh the employer form before saving answers")

            result = record_answer_correction(
                queue,
                app_id,
                ScreeningAnswer(
                    question_id=row["id"], value=value, source=reference, category=category
                ),
                recurring_answer=(
                    ScreeningAnswer(
                        question_id=recurring,
                        value=value,
                        source=reference,
                        scope="recurring",
                        category=category,
                    )
                    if remember
                    else None
                ),
                validate=revalidate,
            )
            message = "Answer saved" + (
                " and remembered for matching questions." if remember else " for this application."
            )
            if result["approval_invalidated"]:
                message += " Previous approval revoked; review the updated application again."
            return after_answer(queue, app_id, message)
        if verb == "approve":
            if (
                review["blockers"]
                or review["fingerprint"] != values.get("review")
                or manual != (values.get("manual") == "yes")
            ):
                raise QueueError("Exact reviewed application is no longer current")
            if quality_status(queue, app)["outcome"] not in PASSING:
                raise QueueError("CV quality is not current")
            # Registered legacy CVs may still be queued. Follow only existing lifecycle edges.
            while True:
                current = queue.repo.get(app_id)
                if current.state in {State.REVIEW, State.APPROVED}:
                    break
                target = {
                    State.ASSESSMENT_REQUIRED: State.QUEUED,
                    State.QUEUED: State.PREPARING,
                    State.PREPARING: State.MATERIALS_READY,
                    State.NEEDS_INPUT: State.MATERIALS_READY,
                    State.MATERIALS_READY: State.REVIEW,
                }.get(current.state)
                if target is None or target not in TRANSITIONS[current.state]:
                    raise QueueError("Application is not eligible for review")
                queue.transition(app_id, current.state, target, reference=reference)
            approve(queue, app_id, values["review"], reference, manual=manual)
            return "Exact application approved. No employer submission initiated."
        if verb == "execute":
            if not live_enabled(settings):
                raise QueueError("Live submission is disabled by the existing safety settings")
            if (
                not review["approval_current"]
                or review["blockers"]
                or review["fingerprint"] != values.get("review")
                or manual != (values.get("manual") == "yes")
            ):
                raise QueueError("Current matching candidate approval is required")
            if manual:
                identifier, _ = reserve(queue, app_id, review["fingerprint"], manual=True)
                return (
                    "Manual application started. Use the verified employer form and record its actual confirmation. Attempt "
                    + identifier
                )
            result = execute(
                queue,
                app_id,
                review["fingerprint"],
                GreenhouseSubmission(
                    settings.orchestration_directory
                    / "submission"
                    / f"application-{app_id}"
                    / "receipt.png"
                ),
            )
            return "Submission attempt: " + friendly(result["state"])
        raise QueueError("Unsupported local action")


class LocalServer(HTTPServer):
    def __init__(self, settings, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.settings = settings
        self.session = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.cookie = "autoapply_" + str(self.server_port)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.bootstrap = secrets.token_urlsafe(32)
        self.message = ""
        self.bad = False

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(20)
        return sock, addr


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def secure_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def authorised(self):
        if not self.secure_host():
            return False
        try:
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return self.server.cookie in c and equal_token(
                c[self.server.cookie].value, self.server.session
            )
        except (ValueError, TypeError):
            return False

    def headers_for(self, status, ctype, nonce, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        # Native Chromium form POSTs under no-referrer use Origin: null.
        # Keep same-origin navigation intact while suppressing external referrers.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; connect-src 'self'",
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def reply(self, status, body, title="Local workspace"):
        nonce = secrets.token_urlsafe(16)
        self.headers_for(status, "text/html; charset=utf-8", nonce)
        self.wfile.write(page(title, body, nonce).encode("utf-8"))

    def redirect(self, path, extra=None):
        self.headers_for(303, "text/plain; charset=utf-8", "", {"Location": path, **(extra or {})})

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if (
            self.secure_host()
            and url.path == "/"
            and self.server.bootstrap
            and equal_token(query.get("key", [""])[0], self.server.bootstrap)
        ):
            self.server.bootstrap = None
            self.redirect(
                "/",
                {
                    "Set-Cookie": f"{self.server.cookie}={self.server.session}; Path=/; HttpOnly; SameSite=Strict"
                },
            )
            return
        if not self.authorised():
            self.reply(
                403,
                "<h2>Private local workspace</h2><p>Open AutoApply HQ using the desktop shortcut.</p>",
            )
            return
        settings = self.server.settings
        msg, bad = self.server.message, self.server.bad
        if url.path != "/progress":
            self.server.message, self.server.bad = "", False
        try:
            if url.path == "/progress":
                raw = query.get("ids", [""])[0]
                if not re.fullmatch(r"[1-9]\d*(?:,[1-9]\d*){0,19}", raw):
                    raise QueueError("Invalid progress request")
                data = {}
                with open_queue(settings) as queue:
                    for app_id in set(map(int, raw.split(","))):
                        app = queue.repo.get(app_id)
                        if not protected(queue.view(app)["vacancy"]):
                            data[str(app_id)] = cv_progress(queue, settings, app)
                payload = json.dumps(data).encode("utf-8")
                self.headers_for(200, "application/json", "", {"Content-Length": str(len(payload))})
                self.wfile.write(payload)
            elif url.path == "/":
                self.reply(200, board(settings, self.server.csrf, query, msg, bad))
            elif match := re.fullmatch(r"/application/([1-9]\d*)", url.path):
                self.reply(
                    200,
                    detail(settings, self.server.csrf, int(match[1]), msg, bad),
                    "Review application",
                )
            elif match := re.fullmatch(r"/cv/([1-9]\d*)/([1-9]\d*)", url.path):
                with open_queue(settings) as queue:
                    app = queue.repo.get(int(match[1]))
                    job = queue.view(app)["vacancy"]
                    if protected(job) or app.materials_version != int(match[2]):
                        raise QueueError("CV version changed")
                    _, response = load_materials(queue.repo, app.id, app.materials_version)
                    if not isinstance(response, NativeHostedResponse):
                        raise QueueError("Native PDF unavailable")
                    files = native_exports(queue.repo, app.id, app.materials_version, response)[
                        "files"
                    ]
                    pdf = next((Path(f) for f in files if f.lower().endswith(".pdf")), None)
                    if pdf is None:
                        raise QueueError(
                            "Verified PDF is unavailable. Review the registered Google Doc instead."
                        )
                    data = pdf.read_bytes()
                    request = queue.load_request(app.id, response.source_request_id)
                    profile = next(
                        e.record for e in request.evidence if e.record.get("kind") == "profile"
                    )
                    filename = cv_pdf_filename(
                        profile["full_name"], request.vacancy.employer, request.vacancy.title
                    )
                self.headers_for(
                    200,
                    "application/pdf",
                    "",
                    {
                        "Content-Disposition": "inline; filename=\"application-cv.pdf\"; filename*=UTF-8''"
                        + quote(filename, safe=""),
                        "Content-Length": str(len(data)),
                    },
                )
                self.wfile.write(data)
            else:
                self.reply(404, "<h2>Page not found</h2>")
        except (QueueError, ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
            self.reply(
                409,
                "<h2>Review unavailable</h2>"
                + notice(str(exc), True)
                + "<p><a href='/'>Return to workspace</a></p>",
            )

    def do_POST(self):
        if not self.authorised():
            self.reply(
                403,
                "<h2>Session unavailable</h2><p>No action was saved. Open the latest AutoApply HQ desktop shortcut and try again.</p>",
            )
            return
        if (
            self.path != "/action"
            or self.headers.get("Origin") != self.server.origin
            or self.headers.get("Sec-Fetch-Site") not in {None, "same-origin"}
            or self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            != "application/x-www-form-urlencoded"
        ):
            self.reply(
                403,
                "<h2>Request rejected</h2><p>No action was saved. Return to the local workspace and refresh before trying again.</p><p><a href='/'>Return to workspace</a></p>",
            )
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 16000:
                raise ValueError("Invalid request size")
            raw = parse_qs(
                self.rfile.read(size).decode("utf-8"), keep_blank_values=True, max_num_fields=20
            )
            if any(len(x) != 1 for x in raw.values()):
                raise ValueError("Repeated fields")
            values = {k: v[0] for k, v in raw.items()}
            if not equal_token(values.get("csrf", ""), self.server.csrf):
                self.reply(
                    403,
                    "<h2>Page verification expired</h2><p>No action was saved. Refresh the workspace before retrying.</p><p><a href='/'>Return to workspace</a></p>",
                )
                return
            if not values.get("action") or not values.get("token"):
                raise ValueError("Missing action or version")
            app_id = int(values["id"])
            if app_id <= 0:
                raise ValueError("Invalid application")
        except (ValueError, KeyError):
            self.reply(
                400,
                "<h2>Invalid action</h2><p>No action was saved. Refresh the application and try again.</p><p><a href='/'>Return to workspace</a></p>",
            )
            return
        try:
            self.server.message = action(self.server.settings, values)
            self.server.bad = False
            if values["action"] in {
                "interest",
                "prepare",
                "answer",
                "location",
                "employer_link",
                "not_applied",
            }:
                try:
                    safe_write(
                        self.server.settings.orchestration_directory
                        / "worker-bridge-wake"
                        / "candidate-action.json",
                        {"application_id": app_id, "at": datetime.now(UTC).isoformat()},
                    )
                except OSError:
                    pass
        except (QueueError, ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
            self.server.message = str(exc)
            self.server.bad = True
        if (
            values.get("return_tab") == "processing"
            and values["action"] == "interest"
            and not self.server.bad
        ):
            self.redirect("/?tab=processing")
        elif values.get("return_tab") == "opportunities" and values["action"] in {
            "prioritise",
            "decline",
        }:
            age = values.get("return_age", "fresh")
            self.redirect(
                "/?"
                + urlencode(
                    {"tab": "opportunities", "age": age if age in {*LABELS, "all"} else "fresh"}
                )
            )
        else:
            self.redirect(f"/application/{app_id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable explicit candidate-operated submission in this local HQ session only",
    )
    args = parser.parse_args()
    settings = Settings()
    if args.live:
        settings = settings.model_copy(update={"dry_run": False, "environment": "production"})
    folder = settings.orchestration_directory / "local-hq-session"
    endpoint = folder / "endpoint.json"
    with ExitStack() as stack:
        try:
            stack.enter_context(runner_lock(folder))
        except QueueError:
            # Do not start another server or expose a session capability.
            # A browser already authenticated to this instance can reopen it.
            try:
                origin = read_json(endpoint)["origin"]
                valid = isinstance(origin, str) and re.fullmatch(
                    r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}", origin
                )
                if valid and int(origin.rsplit(":", 1)[1]) <= 65535 and not args.no_browser:
                    webbrowser.open(origin + "/", new=1)
            except (ValueError, TypeError, KeyError, OSError):
                pass
            print(
                "AutoApply HQ is already running. Use its existing browser or close its console before relaunching.",
                flush=True,
            )
            return
        with LocalServer(settings) as server:
            safe_write(endpoint, {"origin": server.origin})
            try:
                # One-use launch capability, never persisted or printed.
                if not args.no_browser:
                    webbrowser.open(server.origin + "/?key=" + server.bootstrap, new=1)
                print(
                    "AutoApply HQ is running locally. Close this window to stop the interface.",
                    flush=True,
                )
                server.serve_forever()
            finally:
                endpoint.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
