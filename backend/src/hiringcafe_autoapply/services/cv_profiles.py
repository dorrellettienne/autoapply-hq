"""Deterministic private CV planning from an existing authorised request.

This creates evidence selections, not registered materials or ATS results.
"""

import argparse
import json
import re
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta

from ..config import Settings
from ..models.application import PreparationRequest, fingerprint
from ..models.orchestration import OrchestrationRequest
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_queue import ApplicationQueue
from .cv_policy import INTERNAL_LEARNING
from .worker_selection import select_offers

PROFILES = {
    "qa": ("qa", "test", "testing", "quality assurance", "defect", "validation", "debugging"),
    "security": ("security", "cybersecurity", "threat", "soc", "vulnerability", "incident"),
    "automation": ("automation", "rpa", "workflow", "process", "scripting", "integration"),
    "data": ("data", "analytics", "analyst", "sql", "reporting", "etl"),
    "infrastructure": ("cloud", "infrastructure", "it support", "network", "aws", "techops"),
    "implementation": (
        "implementation",
        "application support",
        "technical support",
        "systems",
        "integration",
    ),
    "software": ("software", "developer", "backend", "python", "programming", "git", "api"),
}


def terms(text, keywords):
    return {
        word
        for word in keywords
        if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text.casefold())
    }


def choose_profile(title, family=""):
    # Title is stronger evidence than a broad provider classification.
    for text in (title, family):
        ranked = sorted(
            PROFILES,
            key=lambda k: -sum(len(word.split()) for word in terms(text or "", PROFILES[k])),
        )
        if terms(text or "", PROFILES[ranked[0]]):
            return ranked[0]
    return "general"


def evidence_plan(request):
    profile = choose_profile(request.vacancy.title, request.vacancy.job_family)
    keywords = PROFILES.get(profile, ())
    description = request.vacancy.description or ""
    required = terms(description, keywords)
    preserve = []
    snippets = []
    excluded = []
    by_id = {e.id: e for e in request.evidence}
    for e in request.evidence:
        r = e.record
        kind = r["kind"]
        if e.verification not in {"verified", "self_reported"}:
            excluded.append(e.id)
            continue
        if kind in {"profile", "employment", "education", "certification"}:
            preserve.append(e.id)
            continue
        # Retain only verbatim evidence text, not generated proficiency claims.
        if kind in {"responsibility", "achievement"}:
            parent = by_id.get(r.get("parent_id"))
            if (
                parent is None
                or parent.verification not in {"verified", "self_reported"}
                or parent.record.get("kind") not in {"employment", "project"}
            ):
                excluded.append(e.id)
                continue
            text = r.get("statement")
        elif kind == "project":
            text = r.get("description")
        else:
            excluded.append(e.id)
            continue
        if not text or INTERNAL_LEARNING.search(text):
            excluded.append(e.id)
            continue
        matched = terms(text, keywords)
        snippets.append(
            {
                "id": e.id,
                "kind": kind,
                "parent_id": r.get("parent_id"),
                "text": text,
                "verification": e.verification,
                "role_term_overlap": len(matched & required),
            }
        )
    snippets.sort(key=lambda x: (-x["role_term_overlap"], x["id"]))
    return {
        "status": "private_evidence_plan_only",
        "profile": profile,
        "application_id": request.application_id,
        "source_request_id": request.request_id,
        "preserve_evidence_ids": sorted(preserve),
        "ranked_snippets": snippets,
        "excluded_ids": sorted(excluded),
        "ats_verified": False,
        "ready_for_submission": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--application", type=int, required=True)
    args = parser.parse_args()
    settings = Settings()
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(closing(read_only(settings.application_database_path)))
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidate = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        queue = ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidate),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )
        offers = select_offers(queue, settings, "hosted-chatgpt", datetime.now(UTC))["offers"]
        offer = next(
            (
                o
                for o in offers
                if o["application_id"] == args.application and o["kind"] == "preparation"
            ),
            None,
        )
        if not offer:
            raise QueueError("No currently eligible authorised preparation offer")
        payload = repo.db.execute(
            "SELECT payload FROM orchestration_requests WHERE request_id=?",
            (offer["request_id"],),
        ).fetchone()[0]
        request = OrchestrationRequest.model_validate_json(payload)
        plan = evidence_plan(PreparationRequest.model_validate(request.payload["preparation"]))
        # Output metadata only. Do not publish evidence, modify the master or register a CV.
        print(
            json.dumps(
                {
                    "application_id": plan["application_id"],
                    "profile": plan["profile"],
                    "protected_record_count": len(plan["preserve_evidence_ids"]),
                    "reusable_snippet_count": len(plan["ranked_snippets"]),
                    "excluded_count": len(plan["excluded_ids"]),
                    "plan_fingerprint": fingerprint(plan),
                    "status": plan["status"],
                    "ats_verified": False,
                    "ready_for_submission": False,
                }
            )
        )


if __name__ == "__main__":
    main()
