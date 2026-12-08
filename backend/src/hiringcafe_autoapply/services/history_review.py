"""Batch candidate history review. No inference or automatic submission approval."""

import argparse
import html
import json
import re
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..config import Settings
from ..models.application import State, fingerprint
from ..storage.application_repository import APPLICATION_SCHEMA, ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from ..storage.database import open_database
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_history import BLOCKING, canonical_url, effective_history
from .application_queue import STOP, SUBMISSION, ApplicationQueue
from .history_plan import history_plan
from .hq import protected
from .orchestration import read_json, safe_write
from .worker_claim import open_queue

DIGEST = re.compile(r"[a-f0-9]{64}")


def identity(app, job, history):
    """Bind a candidate's choice to identity and current history, not a changing score."""
    return {
        "application_id": app.id,
        "hiringcafe_id": app.hiringcafe_id,
        "employer": job.employer,
        "title": job.title,
        "location": job.location,
        "posted_at": job.posted_at.isoformat() if job.posted_at else None,
        "requisition_id": job.employer_requisition_id,
        "url": canonical_url(
            job.canonical_application_url or job.application_url or job.hiringcafe_url
        ),
        "history_fingerprint": history["fingerprint"],
    }


def review_items(queue, settings, limit=12):
    plan = history_plan(queue, settings, limit=limit)
    rows = []
    for row in plan["candidate_confirmation"]:
        app = queue.repo.get(row["application_id"])
        view = queue.view(app)
        job = view["vacancy"]
        history = effective_history(queue.repo, app, job)
        binding = identity(app, job, history)
        rows.append(
            {
                **binding,
                "decision_fingerprint": fingerprint(binding),
                "fit": view["effective_score"],
                "other_blockers": row["other_blockers"],
                "unlocks_preparation": row["unlocks_preparation"],
                "remaining_preparation_blocker": row["remaining_preparation_blocker"],
            }
        )
    return {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": "candidate_decisions_required",
        "items": rows,
        "remaining_unknown": plan["candidate_confirmation_total"],
        "possible_duplicates": plan["possible_prior_application_total"],
        "submission_authorised": False,
    }


def validate_decisions(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "decisions"}
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        raise QueueError("Expected versioned candidate history decisions")
    rows = value["decisions"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise QueueError("Choose between one and 100 exact decisions")
    ids = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"application_id", "decision_fingerprint", "decision"}
            or type(row["application_id"]) is not int
            or row["application_id"] <= 0
            or row["application_id"] in ids
            or not isinstance(row["decision_fingerprint"], str)
            or not DIGEST.fullmatch(row["decision_fingerprint"])
            or row["decision"] not in {"not_applied", "already_applied", "unsure"}
        ):
            raise QueueError("Invalid or duplicate explicit history decision")
        ids.add(row["application_id"])
    return rows


def check(queue, row):
    app = queue.repo.get(row["application_id"])
    view = queue.view(app)
    job = view["vacancy"]
    if (
        not job
        or protected(job.employer)
        or app.state in STOP | SUBMISSION | {State.APPROVED}
        or app.history_status != "unknown"
        or job.availability == "closed"
        or "identity_collision" in view["issues"]
    ):
        raise QueueError("History review identity/state is no longer eligible")
    history = effective_history(queue.repo, app, job)
    if history["outcome"] in BLOCKING:
        raise QueueError("New or ambiguous history requires separate reconciliation")
    if fingerprint(identity(app, job, history)) != row["decision_fingerprint"]:
        raise QueueError("Candidate history review context changed; refresh")
    return app


def apply_decisions(queue, value, *, candidate_reference=None, commit=False):
    rows = validate_decisions(value)
    if commit and (not candidate_reference or not candidate_reference.strip()):
        raise QueueError("Explicit candidate decision reference required")
    results = []
    # One transaction for the whole batch. No changes if any exact decision is stale.
    db = queue.repo.db
    if commit:
        db.execute("BEGIN IMMEDIATE")
    try:
        checked = []
        for row in rows:
            if row["decision"] == "unsure":
                results.append(
                    {"application_id": row["application_id"], "status": "unchanged_unsure"}
                )
                continue
            desired = "clear" if row["decision"] == "not_applied" else "previously_submitted"
            app = queue.repo.get(row["application_id"])
            reference = (
                f"Candidate explicit history decision {row['decision_fingerprint']}: "
                f"{candidate_reference.strip()}"
                if candidate_reference
                else None
            )
            if commit and app.history_status == desired and app.history_reference == reference:
                results.append({"application_id": app.id, "status": "replay"})
                continue
            app = check(queue, row)
            checked.append((app, desired, reference))
        for app, desired, reference in checked:
            if commit:
                queue.repo.save(
                    app.model_copy(
                        update={"history_status": desired, "history_reference": reference}
                    )
                )
                queue.repo.event(
                    app.id,
                    "history_reconciled",
                    {
                        "previous": app.history_status,
                        "previous_reference": app.history_reference,
                        "status": desired,
                        "reference": reference,
                    },
                )
            results.append(
                {
                    "application_id": app.id,
                    "status": "recorded" if commit else "would_record",
                    "history_status": desired,
                }
            )
        if commit:
            db.commit()
    except BaseException:
        if commit:
            db.rollback()
        raise
    return {
        "status": "candidate_decisions_recorded" if commit else "preview_only",
        "results": results,
        "submission_authorised": False,
    }


def render(bundle):
    """Local-only review form; copies explicit choices, never calls a backend."""

    def esc(v):
        return html.escape(str(v if v is not None else ""), quote=True)

    rows = []
    for item in bundle["items"]:
        url = item["url"]
        link = f'<a href="{esc(url)}" rel="noreferrer">Vacancy</a>' if url else ""
        priority = (
            "Can unlock CV preparation"
            if item["unlocks_preparation"]
            else ("; ".join(item["other_blockers"]) or "Further checks may be needed")
        )
        rows.append(
            f'<article data-id="{item["application_id"]}" '
            f'data-fp="{esc(item["decision_fingerprint"])}">'
            f"<h2>{esc(item['employer'])} · {esc(item['title'])}</h2>"
            f"<p>#{item['application_id']} | {esc(item['location'])} | "
            f"Fit {esc(item['fit'])}/100 | {link}</p><p>{esc(priority)}</p>"
            "<label>Prior application to this exact role? "
            '<select aria-label="Prior application">'
            '<option value="unsure">Not sure / leave unchanged</option>'
            '<option value="not_applied">No, never applied</option>'
            '<option value="already_applied">Yes, previously applied</option>'
            "</select></label></article>"
        )
    return (
        """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline';
script-src 'unsafe-inline';base-uri 'none';form-action 'none'">
<title>AutoApply history review</title><style>
body{font-family:system-ui;max-width:900px;margin:24px auto;padding:16px;color:#172437}
article{border:1px solid #ccd5df;border-radius:10px;padding:15px;margin:12px 0}
h2{font-size:18px;margin:0}select,button,textarea{font:inherit;padding:8px}
textarea{width:100%;box-sizing:border-box;height:160px}p{line-height:1.5}
</style></head><body><h1>Application history review</h1>
<p>Choose only roles you remember. Leave uncertain roles unchanged.
These choices do not authorise application submission or CV approval.</p>
"""
        + "".join(rows)
        + """
<button id="export">Generate explicit decisions</button>
<p>Copy the generated JSON into ChatGPT for validation and recording.
Nothing is written by this page.</p><textarea id="out" readonly></textarea><script>
document.getElementById('export').addEventListener('click',()=>{
const decisions=[...document.querySelectorAll('article')].map(row=>({
application_id:Number(row.dataset.id),decision_fingerprint:row.dataset.fp,
decision:row.querySelector('select').value})).filter(row=>row.decision!=='unsure');
document.getElementById('out').value=JSON.stringify({version:1,decisions},null,2);
});
</script></body></html>"""
    )


@contextmanager
def writable_queue(settings):
    if (
        len(
            {
                p.resolve()
                for p in (
                    settings.database_path,
                    settings.application_database_path,
                    settings.candidate_database_path,
                )
            }
        )
        != 3
    ):
        raise QueueError("History and candidate databases must remain separate")
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(
                closing(
                    open_database(settings.application_database_path, schema=APPLICATION_SCHEMA)
                )
            )
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidates = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        yield ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--limit", type=int, default=12, choices=range(1, 101))
    p.add_argument("--decisions", type=Path)
    p.add_argument("--candidate-reference")
    p.add_argument("--commit", action="store_true")
    a = p.parse_args()
    s = Settings()
    if a.decisions:
        if a.commit:
            with writable_queue(s) as queue:
                result = apply_decisions(
                    queue,
                    read_json(a.decisions),
                    candidate_reference=a.candidate_reference,
                    commit=True,
                )
        else:
            with open_queue(s) as queue:
                result = apply_decisions(queue, read_json(a.decisions))
    elif a.commit:
        p.error("Explicit decisions are required")
    else:
        with open_queue(s) as queue:
            result = review_items(queue, s, a.limit)
        out = s.orchestration_directory / "history-review"
        safe_write(out / "review.json", result)
        (out / "index.html").write_text(render(result), encoding="utf-8")
        result = {
            "status": result["status"],
            "items": len(result["items"]),
            "unlocks_preparation": sum(x["unlocks_preparation"] for x in result["items"]),
            "remaining_unknown": result["remaining_unknown"],
            "possible_duplicates": result["possible_duplicates"],
            "review_page": str(out / "index.html"),
        }
    print(json.dumps(result))


if __name__ == "__main__":
    main()
