"""Candidate decision metadata. Never changes state or grants approval."""

from ..models.application import State
from .application_submission import preflight
from .quality import PASSING

TERMINAL = {State.SUBMITTED, State.CLOSED, State.WITHDRAWN}
ATTEMPT = {State.SUBMITTING, State.UNVERIFIED, State.FAILED}


def review_summary(queue, app, quality, view):
    """Distinguish registered CVs, quality checks, questions, and actual approval."""
    empty = {
        "approval_ready": False,
        "approval_current": False,
        "review_mode": None,
        "review_fingerprint": None,
        "review_blockers": [],
        "questions": [],
    }
    if app.state in TERMINAL | ATTEMPT or not app.materials_version:
        return empty
    if quality["outcome"] not in PASSING:
        return empty | {"review_blockers": ["materials_quality_not_current"]}
    # Native automatic submission and manual fallback are distinct contracts.
    # Never show a manual snapshot as an automatic-submit approval.
    ordinary = preflight(queue, app.id)
    manual = None
    if ordinary["blockers"]:
        manual = preflight(queue, app.id, manual=True)
    mode, chosen = (
        ("manual", manual) if manual and not manual["blockers"] else ("automatic", ordinary)
    )
    snapshot = chosen["snapshot"]
    questions = sorted(
        {
            f["label"]
            for f in snapshot["fields"]
            if f.get("candidate_input")
            and f.get("requirement") == "required"
            and not f.get("value")
        }
    )
    blockers = sorted(set(chosen["blockers"]) | set(view["issues"]))
    # The existing approve() contract requires REVIEW or APPROVED state.
    # A passing preflight alone is not enough.
    if app.state not in {State.REVIEW, State.APPROVED}:
        blockers.append("application_not_in_review_state")
    current = bool(chosen["approval_current"] and not blockers)
    ready = not blockers and not current
    return {
        "approval_ready": ready,
        "approval_current": current,
        "review_mode": mode,
        "review_fingerprint": chosen["fingerprint"] if ready or current else None,
        "review_blockers": sorted(set(blockers)),
        "questions": questions,
    }


def decision_label(app, summary, workflow):
    if app.state in TERMINAL | ATTEMPT:
        return workflow
    if summary["approval_current"]:
        return workflow | {
            "group": "attention",
            "status": "Current approval recorded",
            "next_action": "Review existing approval; no new submission authorised",
        }
    if summary["approval_ready"]:
        return workflow | {
            "group": "ready",
            "status": "Ready for candidate review",
            "next_action": "Review exact CV and application snapshot",
        }
    if app.state == State.APPROVED:
        return workflow | {
            "group": "attention",
            "status": "Approval needs revalidation",
            "next_action": "Review changed application before any submission",
        }
    if app.materials_version:
        return workflow | {
            "group": "attention",
            "status": "CV registered; review required",
            "next_action": "Resolve quality or application checks",
        }
    return workflow
