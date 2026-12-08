"""Minimal, policy-bound evidence for private screening drafts."""

import re
from datetime import UTC, datetime

from ..models.application import State
from ..storage.application_repository import QueueError
from .application_browser import latest_observation, screening_questions
from .application_queue import STOP, SUBMISSION
from .application_submission import answers

# Permit career facts only. Source locators, candidate contacts, credentials,
# eligibility, preferences, private circumstances and free-form statements are
# deliberately excluded. No new candidate records or authority are created.
FIELDS = {
    "employment": ("employer", "title", "started_on", "ended_on", "date_text"),
    "education": ("institution", "qualification", "subject", "result", "date_text"),
    "certification": ("name", "issuer", "date_text", "expires_on"),
    "project": ("name", "context", "description"),
    "responsibility": ("parent_id", "statement"),
    "achievement": ("parent_id", "statement"),
    "skill_evidence": ("context", "method", "description", "activity_id"),
    "skill": ("name", "proficiency", "evidence_ids"),
}
MANUAL = re.compile(
    r"\b(address|postcode|zip|phone|email|salary|pay|notice|availability|start date|"
    r"citizenship|nationality|visa|sponsor\w*|right to work|work authori[sz]\w*|"
    r"disabilit\w*|health|ethnicity|gender|race|religion|age|birth|criminal|"
    r"consent|agree|declare|certify|reference|relocat\w*|commut\w*|"
    r"years? of experience|how many years|linkedin|github|video|assessment|"
    r"quiz|test question|security clearance)\b",
    re.I,
)
PROSE = re.compile(
    r"\b(summary|cover letter|personal statement|motivation|"
    r"why (?:do you|are you|would you|this role|this company)|"
    r"(?:describe|explain|tell us about) your (?:background|experience|skills|project)|"
    r"what attracts you|what makes you|what would you bring)\b",
    re.I,
)


def question_partition(questions):
    draft, manual = [], []
    for question in questions:
        text = question["prompt"]
        # A mixed or unknown question always remains with the candidate.
        (draft if PROSE.search(text) and not MANUAL.search(text) else manual).append(question["id"])
    return draft, manual


def evidence_projection(candidates, identifiers):
    records = []
    for item in candidates.evidence(identifiers):
        record = item["record"]
        fields = FIELDS.get(record["kind"])
        if not fields:
            continue
        facts = {key: record[key] for key in fields if record.get(key) is not None}
        records.append(
            {
                "id": item["id"],
                "verification": item["verification"],
                "kind": record["kind"],
                "facts": facts,
            }
        )
    # Keep references only to selected records, never expand the policy.
    ids = {item["id"] for item in records}
    for item in records:
        facts = item["facts"]
        for key in ("parent_id", "activity_id"):
            if facts.get(key) not in ids:
                facts.pop(key, None)
        if "evidence_ids" in facts:
            facts["evidence_ids"] = [i for i in facts["evidence_ids"] if i in ids]
    return records


def screening_context(queue, settings, app, questions, timestamp=None, *, registered=False):
    from .bridge import effective_policy
    from .hq import protected

    timestamp = timestamp or datetime.now(UTC)
    draft, manual = question_partition(questions)
    if not draft:
        raise QueueError("screening_candidate_input_only")
    view = queue.view(app)
    job = view["vacancy"]
    if (
        not job
        or protected(job.employer)
        or app.state in STOP | SUBMISSION
        or (app.state == State.APPROVED and not registered)
        or view["issues"]
        or app.history_status != "clear"
        or not view.get("employer_availability")
        or not (job.description or "").strip()
    ):
        raise QueueError("screening_eligibility_unverified")
    row = queue.repo.db.execute(
        "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise QueueError("screening_policy_missing")
    policy = effective_policy(queue.repo, row)
    if (
        timestamp >= policy.expires_at
        or app.id not in policy.application_ids
        or policy.master_document_id != settings.google_cv_document_id
        or policy.private_folder_id != settings.bridge_folder_id
    ):
        raise QueueError("screening_policy_blocked")
    records = evidence_projection(queue.candidates, policy.evidence_ids)
    if not records:
        raise QueueError("screening_evidence_missing")
    return {
        "screening_evidence_version": 1,
        "screening_policy_id": row[0],
        "evidence": records,
        "draft_question_ids": draft,
        "candidate_only_question_ids": manual,
        "writing_quality_version": 2,
    }


def validate_screening_context(queue, settings, request, timestamp=None):
    from .orchestration import vacancy_payload

    app = queue.repo.get(request.application_id)
    view = queue.view(app)
    job = view["vacancy"]
    if not job or job.hiringcafe_id != request.hiringcafe_id:
        raise QueueError("screening_identity_changed")
    current = vacancy_payload(job)
    previous = request.payload.get("vacancy")
    if not isinstance(previous, dict) or (
        {k: v for k, v in previous.items() if k != "hiringcafe_url"}
        != {k: v for k, v in current.items() if k != "hiringcafe_url"}
    ):
        raise QueueError("stale_screening_vacancy")
    obs = latest_observation(queue.repo, app.id)
    if not obs or obs["fingerprint"] != request.payload.get("browser_fingerprint"):
        raise QueueError("stale_screening_form")
    confirmed = answers(queue.repo, app.id)
    current_questions = [q for q in screening_questions(obs) if q["id"] not in confirmed]
    if current_questions != request.payload.get("questions"):
        raise QueueError("stale_screening_questions")
    expected = screening_context(queue, settings, app, current_questions, timestamp)
    if any(request.payload.get(key) != value for key, value in expected.items()):
        raise QueueError("screening_evidence_or_policy_changed")
    return expected


def validate_screening_result(context, result):
    draft = set(context["draft_question_ids"])
    manual = set(context["candidate_only_question_ids"])
    proposed = set(result.suggestions)
    unsupported = set(result.unsupported_question_ids)
    if proposed - draft or proposed & unsupported or proposed | unsupported != draft | manual:
        raise QueueError(
            "Screening response must leave candidate-only fields unresolved "
            "and account for every question"
        )
    if len(unsupported) != len(result.unsupported_question_ids):
        raise QueueError("Duplicate unresolved screening question")
    if not proposed:
        raise QueueError("No useful private screening drafts; candidate review required")
    from .orchestration import validate_writing_review

    validate_writing_review(result.quality_review or {}, context["writing_quality_version"])
    mapping = (result.quality_review or {}).get("question_evidence")
    allowed = {item["id"] for item in context["evidence"]}
    if not isinstance(mapping, dict) or set(mapping) != proposed:
        raise QueueError("Screening suggestions need per-question evidence mappings")
    for ids in mapping.values():
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(i, str) or i not in allowed for i in ids)
            or len(ids) != len(set(ids))
        ):
            raise QueueError("Screening suggestion uses missing or unauthorised evidence")
