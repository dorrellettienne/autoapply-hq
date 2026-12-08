"""Local, read-only HQ dashboard and tracker projection from SQLite authority."""

import argparse
import html
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import Settings
from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .application_cli import queue_summary
from .application_history import canonical_url, effective_history, submission_status
from .bridge import effective_policy
from .hq_workflow import workflow_projection
from .native_cv import get_native
from .orchestration import read_json, safe_write
from .quality import quality_status
from .review_summary import decision_label, review_summary
from .worker_claim import open_queue

HEADERS = [
    "Application ID",
    "Employer",
    "Role",
    "Fit / 100",
    "Vacancy",
    "History",
    "CV version",
    "Preparation",
    "Quality",
    "Workflow",
    "Updated (UTC)",
]


def confirmed_response_outcomes(history):
    """Expose exact, unambiguous employer responses without guessing chronology."""
    if history["outcome"] != "confirmed_previous_application":
        return []
    return sorted(
        {
            m["status"]
            for m in history["evidence"]
            if m["confidence"] == "exact"
            and not m.get("conflict")
            and m["status"] in {"acknowledged", "assessment", "interview", "rejected", "withdrawn"}
        }
    )


def projection(settings):
    stamp = datetime.now(UTC)
    with open_queue(settings) as queue:
        views = queue.queue()
        policy_row = queue.repo.db.execute(
            "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        policy = effective_policy(queue.repo, policy_row)
        allowed = (
            policy.application_ids
            if policy
            and policy.expires_at > stamp
            and policy.master_document_id == settings.google_cv_document_id
            and policy.private_folder_id == settings.bridge_folder_id
            else []
        )
        workflows = workflow_projection(
            queue.repo.db,
            [queue_summary(v) | {"protected": False} for v in views],
            allowed,
            stamp,
        )
        rows = []
        outcome_counts = Counter()
        quality_counts = Counter()
        history_counts = Counter()
        ambiguous = 0
        for view in views:
            app, job = view["application"], view["vacancy"]
            workflow = workflows[str(app.id)]
            history = effective_history(queue.repo, app, job)
            history_counts[app.history_status] += 1
            # Count distinct applications per outcome, never raw email count.
            if history["outcome"] == "confirmed_previous_application":
                outcome_counts.update(
                    {
                        m["status"]
                        for m in history["evidence"]
                        if m["confidence"] == "exact" and not m.get("conflict")
                    }
                )
            elif history["outcome"] in {
                "probable_previous_application",
                "conflicting_records",
                "manual_review_required",
            }:
                ambiguous += 1
            quality = {"outcome": "not_assessed"}
            cv_url = None
            summary = {
                "approval_ready": False,
                "approval_current": False,
                "review_mode": None,
                "review_fingerprint": None,
                "review_blockers": [],
                "questions": [],
            }
            if app.materials_version:
                try:
                    quality = quality_status(queue, app)
                    native = get_native(queue.repo, app.id, app.materials_version)
                    cv_url = native["copy"]["document_url"] if native.get("copy") else None
                    if cv_url and not cv_url.startswith("https://docs.google.com/document/d/"):
                        cv_url = None
                    summary = review_summary(queue, app, quality, view)
                except (QueueError, OSError, ValueError, KeyError, TypeError):
                    quality = {"outcome": "review_required"}
                    summary["review_blockers"] = ["review_snapshot_unverified"]
            quality_counts[quality["outcome"]] += bool(app.materials_version)
            workflow = decision_label(app, summary, workflow)
            submission = submission_status(queue.repo, app, history)
            if submission != "none":
                workflow = workflow | {
                    "group": "history" if submission == "confirmed" else "attention",
                    "status": "Application recorded as submitted" if submission == "confirmed"
                    else "Submission recorded; confirmation needed",
                    "next_action": "No further submission needed" if submission == "confirmed"
                    else "Check employer confirmation; do not submit again",
                }
                summary = summary | {
                    "approval_ready": False, "approval_current": False,
                    "review_fingerprint": None, "questions": [],
                }
            rows.append(
                {
                    **queue_summary(view),
                    **workflow,
                    "history_status": app.history_status,
                    "history_outcome": history["outcome"],
                    "confirmed_response_outcomes": confirmed_response_outcomes(history),
                    "materials_version": app.materials_version,
                    "quality": quality["outcome"],
                    "cv_url": cv_url,
                    **summary,
                    "url": canonical_url(
                        job.canonical_application_url or job.application_url or job.hiringcafe_url
                    )
                    if job
                    else None,
                }
            )
        days = Counter()
        zone = ZoneInfo(settings.timezone)
        for _app_id, recorded_at in queue.repo.db.execute(
            "SELECT application_id,min(recorded_at) FROM application_events "
            "WHERE action='materials_registered' GROUP BY application_id"
        ):
            days[datetime.fromisoformat(recorded_at).astimezone(zone).date().isoformat()] += 1
        windows = dict(
            queue.repo.db.execute(
                "SELECT coverage,count(*) FROM recruitment_windows GROUP BY coverage"
            )
        )
    health_path = settings.orchestration_directory / "health.json"
    health = read_json(health_path) if health_path.exists() else {}
    return {
        "generated_at": stamp.isoformat(),
        "applications": rows,
        "counts": dict(Counter(r["group"] for r in rows)),
        "history_counts": dict(history_counts),
        "quality_counts": dict(quality_counts),
        "confirmed_outcomes": dict(outcome_counts),
        "ambiguous_outcomes": ambiguous,
        "history_window_coverage": windows,
        "first_prepared_by_day": dict(sorted(days.items())),
        "last_cycle": health.get("finished_at"),
        "health": health.get("status", "unknown"),
        "dry_run": settings.dry_run,
        "submission_enabled": False,
    }


def tracker_rows(data):
    rows = [HEADERS]
    for row in data["applications"]:
        rows.append(
            [
                row["id"],
                row["employer"] or "",
                row["title"] or "",
                row["score"] if row["score"] is not None else "",
                row["availability"] or "unknown",
                row["history_status"]
                + (
                    "; outcomes: " + ", ".join(row["confirmed_response_outcomes"])
                    if row.get("confirmed_response_outcomes")
                    else ""
                ),
                row["materials_version"] or "",
                row.get("preparation_state") or "",
                row["quality"],
                row["status"],
                data["generated_at"],
            ]
        )
    return {"rows": rows, "fingerprint": fingerprint(rows)}


def render(data):
    # All dynamic content is HTML-escaped, and links are prevalidated.
    def esc(value):
        return html.escape(str(value if value is not None else ""), quote=True)

    summary = [
        ("Applications", len(data["applications"])),
        ("CVs registered", sum(bool(r["materials_version"]) for r in data["applications"])),
        ("Ready for review", data["counts"].get("ready", 0)),
        ("Unknown history", data["history_counts"].get("unknown", 0)),
    ]
    cards = "".join(
        f'<div class="metric"><span>{esc(k)}</span><b>{v}</b></div>' for k, v in summary
    )
    entries = []
    priority = {"ready": 0, "preparing": 1, "attention": 2, "new": 3, "history": 4}
    ordered = sorted(
        data["applications"],
        key=lambda r: (
            priority.get(r["group"], 5),
            -(r["score"] if r["score"] is not None else -1),
            r["id"],
        ),
    )
    for r in ordered:
        links = ""
        if r["cv_url"]:
            links += f'<a rel="noreferrer" href="{esc(r["cv_url"])}">Open CV</a>'
        if r["url"]:
            links += f'<a rel="noreferrer" href="{esc(r["url"])}">Vacancy</a>'
        issues = "; ".join(
            x.replace("_", " ") for x in dict.fromkeys(r["issues"] + r.get("review_blockers", []))
        )
        questions = "; ".join(r["questions"])
        detail = f"{issues}. {questions}".strip(". ")
        if r.get("approval_ready"):
            detail = (
                f"{r['review_mode'].title()} review; exact snapshot must be approved. " + detail
            )
        fit = "Pending" if r["score"] is None else f"{r['score'] / 10:g}/10"
        entries.append(
            f'<tr data-group="{esc(r["group"])}"><td><strong>{esc(r["employer"])}</strong>'
            f'<div class="sub">{esc(r["title"])} · #{r["id"]}</div></td>'
            f"<td>{esc(fit)}</td><td>{esc(r['status'])}</td>"
            f"<td>{esc(r['history_status'].replace('_', ' '))}</td>"
            f'<td>{esc(detail)}</td><td class="links">{links}</td></tr>'
        )
    outcomes = ", ".join(
        f"{k.replace('_', ' ')}: {v}" for k, v in data["confirmed_outcomes"].items()
    )
    page = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none';style-src 'unsafe-inline';script-src 'unsafe-inline';base-uri 'none'">
<title>AutoApply HQ · Local workspace</title><style>
:root{color-scheme:light dark;font-family:system-ui,sans-serif}
body{margin:0;padding:32px;max-width:1500px;margin-inline:auto;background:#f5f7fa;color:#172437}
h1{font-size:28px;margin:0 0 8px}p{line-height:1.5}.sub{font-size:13px;color:#516177}
.meta{font-size:13px;color:#516177}.metrics{display:grid;grid-template-columns:repeat(4,1fr);
gap:12px;margin:24px 0}.metric{background:#fff;border:1px solid #d9e2eb;border-radius:10px;
padding:16px;display:flex;flex-direction:column;gap:7px}.metric b{font-size:28px}
.controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:24px 0 12px}
input,select{font:inherit;padding:10px;border:1px solid #b6c4d1;border-radius:7px;
background:#fff;color:#172437}input{flex:1;min-width:220px}
table{width:100%;border-collapse:collapse;background:#fff;font-size:14px}
th,td{text-align:left;padding:13px 12px;border-bottom:1px solid #e1e7ee;vertical-align:top}
th{background:#e7edf4;position:sticky;top:0}td:first-child{width:25%}td:nth-child(5){width:29%}
a{color:#185bb5;text-decoration:none}a:hover{text-decoration:underline}.links a{display:block;
white-space:nowrap;margin-bottom:8px}
.scroll{overflow:auto;border:1px solid #d9e2eb;border-radius:8px}
@media(max-width:750px){body{padding:15px}.metrics{grid-template-columns:1fr 1fr}
table{min-width:780px}}
</style></head><body><h1>AutoApply HQ</h1>
<p class="meta">Local read-only workspace · private preparation only · no submission controls</p>
"""
    page += (
        f'<p class="meta">Snapshot {esc(data["generated_at"])} · runner: {esc(data["health"])}'
        f' · last cycle {esc(data["last_cycle"])}</p><div class="metrics">{cards}</div>'
        f"<p>Known exact application outcomes: {esc(outcomes or 'none')}. "
        f"{data['ambiguous_outcomes']} ambiguous histories require review. "
        "Incomplete coverage: no conversion rates inferred.</p>"
    )
    page += '<p><a href="../history-review/index.html">Review prior applications in a batch</a></p>'
    page += """<div class="controls"><input id="search" placeholder="Search employer, role or ID"
 aria-label="Search applications"><select id="group" aria-label="Filter application status">
<option value="all">All applications</option><option value="attention">Needs attention</option>
<option value="preparing">Preparing</option><option value="ready">Ready to review</option>
<option value="new">New</option><option value="history">History</option></select>
<span id="count" aria-live="polite"></span></div><div class="scroll"><table>
<thead><tr><th>Application</th><th>Fit</th><th>Status</th><th>History</th>
<th>What needs attention</th><th>Links</th></tr></thead><tbody>"""
    page += "".join(entries)
    page += """</tbody></table></div><script>
const search=document.getElementById('search'),group=document.getElementById('group');
function filter(){let visible=0;const q=search.value.toLowerCase();
for(const row of document.querySelectorAll('tbody tr')){
const show=(group.value==='all'||row.dataset.group===group.value)
&&row.textContent.toLowerCase().includes(q);row.hidden=!show;if(show)visible++;}
document.getElementById('count').textContent=visible+' applications';}
search.addEventListener('input',filter);group.addEventListener('change',filter);filter();
</script></body></html>"""
    return page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracker-only", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    data = projection(settings)
    folder = Path(settings.orchestration_directory) / "dashboard"
    plan = tracker_rows(data)
    safe_write(folder / "tracker.json", plan)
    if args.tracker_only:
        print(json.dumps({"rows": len(plan["rows"]), "fingerprint": plan["fingerprint"]}))
        return
    safe_write(folder / "snapshot.json", data)
    path = folder / "index.html"
    temporary = folder / "index.pending"
    temporary.write_text(render(data), encoding="utf-8")
    temporary.replace(path)
    print(
        json.dumps(
            {
                "path": str(path.resolve()),
                "applications": len(data["applications"]),
                "counts": data["counts"],
                "outcomes": data["confirmed_outcomes"],
                "history_counts": data["history_counts"],
                "ambiguous": data["ambiguous_outcomes"],
                "prepared_by_day": data["first_prepared_by_day"],
            }
        )
    )


if __name__ == "__main__":
    main()
