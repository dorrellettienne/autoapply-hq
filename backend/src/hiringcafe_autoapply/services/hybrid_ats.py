"""Hybrid CV checks: exact job terms in Python; actual ATS and AI reviews separately."""

import argparse
import json
import re
import unicodedata
from pathlib import Path

from ..models.application import fingerprint
from ..models.materials import ATSStage
from ..storage.application_repository import QueueError


def normalise(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def contains(text, term):
    return bool(re.search(r"(?<!\w)" + re.escape(normalise(term)) + r"(?!\w)", normalise(text)))


def keyword_check(description, cv, terms, title=None):
    if not isinstance(description, str) or not description.strip() or not cv.strip():
        raise QueueError("Full job description and CV text are required")
    if not 1 <= len(terms) <= 60:
        raise QueueError("Supply one to sixty distinct role-specific terms")
    seen = set()
    matched, missing = [], []
    for term in terms:
        if not isinstance(term, str) or not 1 <= len(normalise(term)) <= 100:
            raise QueueError("Invalid job term")
        key = normalise(term)
        if key in seen or not (contains(title or "", term) or contains(description, term)):
            raise QueueError(
                "Each distinct term must occur in the vacancy title or exact job description"
            )
        seen.add(key)
        (matched if contains(cv, term) else missing).append(term)
    return {
        "keyword_match_rate": round(100 * len(matched) / len(terms), 2),
        "matched_keywords": matched,
        "missing_keywords": missing,
    }


def build_stage(description, cv, terms, structure, title=None):
    """Use the actual plugin response, not an inferred ATS structure score."""
    if not {"score", "grade", "checks", "top_fixes"} <= structure.keys():
        raise QueueError("Actual ATS structural response is incomplete")
    stage = ATSStage(
        source_text_fingerprint=fingerprint(cv),
        assessed_text_fingerprint=fingerprint(cv),
        structure_score=structure["score"],
        structure_grade=structure["grade"],
        structure_checks=structure["checks"],
        recommendations=structure["top_fixes"],
        **keyword_check(description, cv, terms, title),
    )
    return {"stage": stage.model_dump(mode="json"), "structure_receipt": fingerprint(structure)}


def validate_hybrid(report, request, final_text, initial_text=None):
    """Run before registration. Existing legacy reports keep their exact hashes."""
    if report.version == 1:
        return
    provenance = report.hybrid_review
    if provenance is None:
        raise QueueError("Hybrid review provenance missing")
    if not request.vacancy.description:
        raise QueueError("Hybrid review requires the full description")
    stages = (
        (
            report.final,
            final_text,
            provenance.final_structure_result,
            provenance.final_structure_receipt,
        ),
        (
            report.initial,
            initial_text,
            provenance.initial_structure_result,
            provenance.initial_structure_receipt,
        ),
    )
    for stage, cv, structure, receipt in stages:
        if fingerprint(structure) != receipt:
            raise QueueError("Hybrid structural receipt does not match its recorded result")
        if cv is None:
            continue
        calculated = build_stage(
            request.vacancy.description, cv, provenance.keyword_terms, structure,
            getattr(request.vacancy, "title", None),
        )
        if stage.model_dump(mode="json") != calculated["stage"]:
            raise QueueError(
                "Hybrid structural or keyword results do not match the exact CV and job"
            )
    lines = {
        line.strip().lstrip("-•* ").strip() for line in final_text.splitlines() if line.strip()
    }
    scores = []
    reviewed = set()
    for bullet in report.bullet_review.bullets:
        if (
            not bullet.original
            or bullet.original.strip().lstrip("-•* ").strip() not in lines
            or bullet.original in reviewed
            or bullet.score is None
            or not bullet.draft
        ):
            raise QueueError("Bullet review must score distinct exact final CV statements")
        reviewed.add(bullet.original)
        scores.append(bullet.score)
    if not scores or abs(report.bullet_review.average_score - sum(scores) / len(scores)) > 0.011:
        raise QueueError("Bullet review average does not match the recorded scores")
    if provenance.bullet_outcome != "supported":
        raise QueueError("Hybrid bullet review requires candidate reconciliation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    # Input is private, local, exact text plus genuine tool output. No external calls.
    result = build_stage(
        data["description"], data["cv"], data["terms"], data["structure"], data.get("title")
    )
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
