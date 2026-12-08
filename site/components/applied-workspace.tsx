"use client";

import { useCallback, useEffect, useState, type ReactNode } from "react";
import type { Application, Vacancy } from "@/lib/hq-read";
import { ApplicationOutcomes, type Outcome } from "./application-outcomes";
import { AppliedCorrection, type CorrectionReceipt } from "./applied-correction";
import type { AnswerCommandResult } from "@/lib/answer-editor";

type Pair = { application: Application; vacancy: Vacancy };
const labels: Record<string, string> = {
  applied: "Applied", acknowledged: "Acknowledged", assessment: "Assessment",
  interview: "Interview", offer: "Offer", hired: "Hired", rejected: "Rejected",
  withdrawn: "Withdrawn", other: "Update recorded",
};
function dateLabel(value: string) {
  return value ? new Intl.DateTimeFormat("en-GB", { dateStyle: "medium" }).format(new Date(value)) : "Not recorded";
}

export function AppliedWorkspace({ pairs, selected, renderDetails, receipts, correct }: {
  pairs: Pair[]; selected?: string; renderDetails: (pair: Pair) => ReactNode;
  receipts: CorrectionReceipt[];
  correct: (application: Application, reason: string) => Promise<AnswerCommandResult | null>;
}) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [sort, setSort] = useState("recent");
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState<number | null>(selected ? Number(selected) : null);
  const [records, setRecords] = useState<Record<number, Outcome[]>>({});
  const [errors, setErrors] = useState<number[]>([]);
  const ids = pairs.map(p => p.application.id).join(",");
  const update = useCallback((id: number, rows: Outcome[]) => {
    setRecords(current => ({ ...current, [id]: rows }));
    setErrors(current => current.filter(value => value !== id));
  }, []);
  useEffect(() => { if (selected) setOpen(Number(selected)); }, [selected]);
  useEffect(() => {
    let active = true;
    setErrors([]);
    void Promise.all(ids.split(",").filter(Boolean).map(async value => {
      const id = Number(value);
      try {
        const response = await fetch(`/api/outcomes?application_id=${id}`, { cache: "no-store" });
        const body = await response.json() as { outcomes?: Outcome[] };
        if (!response.ok || !Array.isArray(body.outcomes)) throw new Error("Unavailable");
        if (active) update(id, body.outcomes);
      } catch { if (active) setErrors(current => [...current, id]); }
    }));
    return () => { active = false; };
  }, [ids, update]);
  const rows = pairs.map(pair => {
    const latest = records[pair.application.id]?.[0];
    const published = pair.application.history.outcomes;
    const status = latest?.outcome || ["withdrawn", "rejected", "interview", "assessment", "acknowledged"].find(value => published.includes(value as typeof published[number])) || "applied";
    const date = latest?.outcomeDate || [...pair.application.history.events].map(e => e.at).sort().at(-1) || "";
    return { ...pair, latest, status, date };
  });
  const matches = rows.filter(({ vacancy, status }) =>
    `${vacancy.employer} ${vacancy.title}`.toLowerCase().includes(query.trim().toLowerCase()) &&
    (filter === "all" || status === filter)
  ).sort((a, b) => sort === "company" ? a.vacancy.employer.localeCompare(b.vacancy.employer)
    : sort === "role" ? (a.vacancy.title || "").localeCompare(b.vacancy.title || "")
    : b.date.localeCompare(a.date) || b.application.id - a.application.id);
  const pages = Math.max(1, Math.ceil(matches.length / 10));
  const currentPage = Math.min(page, pages);
  const visible = matches.slice((currentPage - 1) * 10, currentPage * 10);
  return <section className="applied-workspace" aria-label="Applied applications">
    <div className="applied-intro"><h2>Your applications</h2><p className="muted">Track replies and next steps. Open an application to add an outcome or view its details.</p></div>
    <dl className="applied-summary">
      <div><dt>Applications</dt><dd>{rows.length}</dd></div>
      <div><dt>Interviews</dt><dd>{rows.filter(row => row.status === "interview").length}</dd></div>
      <div><dt>Offers</dt><dd>{rows.filter(row => ["offer", "hired"].includes(row.status)).length}</dd></div>
      <div><dt>Closed</dt><dd>{rows.filter(row => ["rejected", "withdrawn"].includes(row.status)).length}</dd></div>
    </dl>
    {errors.length > 0 && <p role="status" className="waiting-note">Some outcome updates could not be loaded. Open an application to retry; saved application records remain available.</p>}
    <div className="applied-filters">
      <label>Search applications<input type="search" placeholder="Company or job title" value={query} onChange={event => { setQuery(event.target.value); setPage(1); }} /></label>
      <label>Status<select value={filter} onChange={event => { setFilter(event.target.value); setPage(1); }}><option value="all">All statuses</option>{Object.entries(labels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <label>Sort by<select value={sort} onChange={event => { setSort(event.target.value); setPage(1); }}><option value="recent">Latest activity</option><option value="company">Company A–Z</option><option value="role">Job title A–Z</option></select></label>
    </div>
    <div className="applied-results"><p role="status">{matches.length} of {rows.length} applications</p>{(query || filter !== "all") && <button type="button" className="text-button" onClick={() => { setQuery(""); setFilter("all"); setPage(1); }}>Clear filters</button>}</div>
    <div className="applied-list">{visible.map(row => <article className="applied-item" key={row.application.id} id={`application-${row.application.id}`}>
      <div className="applied-row">
        <div className="applied-identity"><p>{row.vacancy.employer}</p><h3><button type="button" className="applied-title" aria-expanded={open === row.application.id} aria-controls={`applied-details-${row.application.id}`} onClick={() => setOpen(open === row.application.id ? null : row.application.id)}>{row.vacancy.title || "Application"}</button></h3></div>
        <span className={`applied-status status-${row.status}`}>{labels[row.status] || "Applied"}</span>
        <div className="applied-activity"><span>Last activity</span><time dateTime={row.date || undefined}>{dateLabel(row.date)}</time></div>
        <button type="button" className="button" aria-expanded={open === row.application.id} aria-controls={`applied-details-${row.application.id}`} onClick={() => setOpen(open === row.application.id ? null : row.application.id)}>{open === row.application.id ? "Close details" : "View / add update"}</button>
      </div>
      {open === row.application.id && <div className="applied-detail" id={`applied-details-${row.application.id}`}>
        <div className="applied-detail-links">{renderDetails(row)}</div>
        <ApplicationOutcomes applicationId={row.application.id} onChange={update} />
        <AppliedCorrection application={row.application} receipts={receipts} correct={correct} />
      </div>}
    </article>)}</div>
    {!matches.length && <div className="applied-empty"><h3>{rows.length ? "No applications match" : "No confirmed applications yet"}</h3><p>{rows.length ? "Try another company, job title or status." : "Applications appear here after submission is confirmed."}</p></div>}
    {pages > 1 && <nav className="applied-pagination" aria-label="Applied pages"><button className="button" disabled={currentPage === 1} onClick={() => setPage(currentPage - 1)}>Previous</button><span>Page {currentPage} of {pages}</span><button className="button" disabled={currentPage === pages} onClick={() => setPage(currentPage + 1)}>Next</button></nav>}
  </section>;
}
