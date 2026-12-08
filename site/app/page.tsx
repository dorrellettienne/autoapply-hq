"use client";



import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";

import { Activity, BriefcaseBusiness, ClipboardCheck, LayoutDashboard, LockKeyhole, RefreshCw, Settings2 } from "lucide-react";

import { mergeApplicationStates, postingFilter, stages, syncState, type Application, type Projection, type Vacancy } from "@/lib/hq-read";



import { commandSettled, commandsOnlyPoll, commandPollUrl } from "@/lib/command-state";
import { reviewGroup, canRevokeApproval, nextStep, preparationTrack, verificationTrack } from "@/lib/workflow-state";
import { descriptionBlocks } from "@/lib/job-description";

import { canConfirmManualOutcome, canOfferSelfService, canPreviewSelfService, submissionPresentation, manualContinuationMessage } from "@/lib/manual-continuation";
import { ManualContinuation } from "@/components/manual-continuation";
import { ScreeningAnswer, savedAnswer } from "@/components/screening-answer";
import { AppliedWorkspace } from "@/components/applied-workspace";

import type { AnswerCommandResult } from "@/lib/answer-editor";



const navigation = [

  { key: "overview", label: "Overview", icon: LayoutDashboard },

  { key: "discover", label: "Opportunities", icon: BriefcaseBusiness },

  { key: "pipeline", label: "Preparing", icon: Activity },

  { key: "review", label: "Review", icon: ClipboardCheck },

  { key: "history", label: "Applied", icon: BriefcaseBusiness },

  { key: "settings", label: "Permissions", icon: Settings2 },

] as const;

type Section = typeof navigation[number]["key"];

type Receipt = { id: string; action: string; application_id: number; status: string; updated_at: string; result?: Record<string, unknown> | null };

type Snapshot = { projection: Projection | null; received_at: string | null; commands: Receipt[] };

type Dates = "all" | "fresh" | "week" | "older" | "unknown";

type Verification = "all" | "verified" | "unverified";

type WorkArrangement = "all" | NonNullable<Vacancy["arrangement"]>;

type Pair = { application: Application; vacancy: Vacancy };

type SendCommand = (action: string, applicationId: number, payload: Record<string, unknown>) => Promise<AnswerCommandResult | null>;



const stageLabels: Record<Application["stage"], string> = {

  awaiting_preparation: "Awaiting preparation",

  processing: "Processing",

  needs_candidate_input: "Needs your input",

  system_blocked: "System blocked or failed",

  ready_for_review: "Ready for review",

  approved: "Approved",

  submission_uncertain: "Submission uncertain",

  confirmed_submission: "Applied",

  closed: "Closed or withdrawn",

};



const labels: Record<string, string> = {

  assessment_stale: "Suitability assessment is out of date",

  assessment_undated: "Suitability assessment date is unverified",

  assessment_missing: "Suitability assessment is pending",

  assessment_conflicting: "Suitability results conflict",

  employer_open_form_unverified: "Employer form needs verification",

  exact_destination_requires_fresh_inspection: "Employer destination needs a fresh check",

  materials_quality_not_current: "CV quality needs a current assessment",

  required_cover_letter_missing: "Required cover letter attachment is missing",

  application_fields_unverified: "Screening fields need verification",

  required_field_unresolved: "A required field needs system review",

  suitability_missing_or_exception_unconfirmed: "Suitability needs confirmation",

  review_data_unavailable: "Review data is unavailable",

  vacancy_unknown: "Vacancy availability is unverified",

  vacancy_closed: "The vacancy is closed",

  history_duplicate_review: "Previous application evidence needs review",

  submission_history_unknown: "Previous application history is unconfirmed",

  not_assessed: "Quality assessment pending",

  awaiting_claim: "Waiting for a worker to claim the request",

  awaiting_worker: "Worker claim is active",

  worker_unverified: "Worker claim is unverified",

  backoff: "Waiting for a retry",

  scope_unverified: "Scope unverified",

  passed_with_warnings: "Passed with warnings",

};



function human(value: string) {

  return labels[value] ?? value.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());

}



function dateLabel(value: string | null) {

  if (!value) return "Unavailable";

  if (value.length === 10) return value + " (date only)";

  const date = new Date(value);

  return Number.isNaN(+date) ? "Unavailable" : new Intl.DateTimeFormat("en-GB", {

    dateStyle: "medium", timeStyle: "short", timeZone: "Europe/London",

  }).format(date) + " UK";

}



function salaryLabel({ minimum, maximum, currency, frequency }: Vacancy["salary"]) {

  const amount = (value: number) => value.toLocaleString("en-GB");

  if (minimum === null && maximum === null) return "Salary unavailable";

  const range = minimum === null ? "Up to " + amount(maximum!) : (

    maximum === null ? "From " + amount(minimum) :

      minimum === maximum ? amount(minimum) : amount(minimum) + "–" + amount(maximum)

  );

  return [currency, range, frequency && "/ " + frequency].filter(Boolean).join(" ");

}



function currentLocation() {

  const [key, selected] = window.location.hash.slice(1).split("/");

  const section = navigation.find((item) => item.key === key)?.key ?? "discover";

  return { section, selected };

}



function Panel({ title, children }: { title: string; children: ReactNode }) {

  return <section className="panel"><h2>{title}</h2>{children}</section>;

}



function Items({ items, empty }: { items: string[]; empty: string }) {

  return items.length ? <ul className="items">{items.map((item) => <li key={item}>{item}</li>)}</ul> : <p className="muted">{empty}</p>;

}



function VacancyLink({ vacancy }: { vacancy: Vacancy }) {

  const url = sourceLink(vacancy.listing_url, true);

  return url ? <a className="vacancy-link" href={url} target="_blank" rel="noopener noreferrer" onClick={event => event.stopPropagation()} aria-label={`Open original vacancy listing for ${vacancy.title} at ${vacancy.employer} (new tab)`}>View vacancy</a> : null;

}



function Role({ vacancy }: { vacancy: Vacancy }) {

  return <span className="role"><span className="role-title-line"><strong>{vacancy.title || "Role title unavailable"}</strong><VacancyLink vacancy={vacancy} /></span><span>{vacancy.employer}</span></span>;

}



function Stage({ application }: { application: Application }) {

  const label = submissionPresentation(application)?.label ?? (application.questions.length ? "Waiting for your answer"

    : application.approval === "needs_recheck" ? "Review updated information"

    : application.cv && !application.review_ready && application.approval !== "current" && ["passed", "passed_with_warnings"].includes(application.cv.quality) ? "CV prepared · checks pending"

    : application.blockers.includes("materials_quality_not_current") ? "Checking CV quality"

    : application.preparation === "queued" ? "Queued for the AI worker"

    : stageLabels[application.stage]);

  return <span className={"pill " + application.stage}>{label}</span>;

}function WorkflowTracks({ application, vacancy }: { application: Application; vacancy: Vacancy }) {
  const preparation = preparationTrack(application);
  const verification = verificationTrack(application, vacancy);
  return <div className="workflow-tracks" aria-label="Application workflow progress">
    <section aria-label="Application preparation"><h3>Application preparation</h3>
      <p role="status">{preparation.label}</p>
      <progress aria-label="Application preparation progress" max={5} value={preparation.step} />
      {application.progress && <p className="muted">{application.progress.label}</p>}
      {preparation.attention && <p className="muted">Preparation needs intervention before it can continue.</p>}
    </section>
    <section aria-label="Employer verification"><h3>Employer verification</h3>
      <p role="status">{verification.label}</p>
      <progress aria-label="Employer verification progress" max={6} value={verification.step} />
      {application.verification_progress && <p className="muted">{application.verification_progress.message}</p>}
      {application.verification_progress?.next_attempt_at && <p className="muted">Next eligible check {dateLabel(application.verification_progress.next_attempt_at)}</p>}
    </section>
  </div>;
}



function selectedApplication(app: Application) {

  return app.selected ?? Boolean(app.cv || (app.progress?.stage ?? 0) >= 2 || app.history.events.some(event => ["private_preparation_interest", "preparation_request_exported"].includes(event.action)));

}



function sourceLink(raw: string | null | undefined, listing: boolean) {

  if (!raw) return null;

  try {

    const url = new URL(raw);

    const isListing = /(^|\.)hiringcafe\.com$|(^|\.)hiring\.cafe$/i.test(url.hostname);

    return url.protocol === "https:" && !url.username && !url.password && isListing === listing ? raw : null;

  } catch { return null; }

}



function VacancyDetails({row, application}: {row: Vacancy; application?: Application}) {

  const [expanded, setExpanded] = useState(false);

  const [description, setDescription] = useState("");

  useEffect(() => {

    let active = true;

    setDescription("");

    if (expanded && row.description_gzip) {

      async function decode(encoded: string) {

        try {

          const blob = new Blob([Uint8Array.from(atob(encoded), c => c.charCodeAt(0))]);

          const value = await new Response(blob.stream().pipeThrough(new DecompressionStream("gzip"))).text();

          if (active) setDescription(value);

        } catch { if (active) setDescription("The stored description could not be displayed."); }

      }

      void decode(row.description_gzip);

    }

    return () => { active = false; };

  }, [expanded, row.description_gzip]);

  const listing = sourceLink(row.listing_url, true);

  const destination = sourceLink(row.verified_destination, false) || sourceLink(application?.review_snapshot?.employer_url, false);

  return <details onToggle={e => setExpanded(e.currentTarget.open)}><summary>Vacancy details and source links</summary>

    <p>{listing ? <a href={listing} target="_blank" rel="noreferrer">Original HiringCafe listing</a> : "Original listing link unavailable"}</p>

    <p>{destination ? <a href={destination} target="_blank" rel="noreferrer">Verified employer vacancy</a> : "Verified employer link unavailable"}</p>

    <p>{salaryLabel(row.salary)} · {row.location || "Location unavailable"} · {row.arrangement || "Arrangement unavailable"} · Posted {dateLabel(row.posted_at)}</p>

    <details className="job-description">

      <summary>Read full job description</summary>

      <div className="job-description-body" role="region" aria-label="Full job description" tabIndex={0}>

        {descriptionBlocks(row.description_gzip ? description || "Loading description…" : "No description recorded.").map((block, index) => block.kind === "heading" ? <h4 key={index}>{block.text}</h4> : <p className={block.kind === "bullet" ? "source-bullet" : undefined} key={index}>{block.text}</p>)}

      </div>

    </details>

    {row.requirements_summary && <p>{row.requirements_summary}</p>}

    {([["Essential requirements",row.essential],["Desirable requirements",row.desirable],["Qualifications",row.qualification_requirements],["Experience",row.experience],["Skills gaps",row.suitability.gaps]] as const).filter(([,items]) => items?.length).map(([label,items]) => <div key={label}><h3>{label}</h3><Items items={items ?? []} empty="No separate details recorded." /></div>)}

    {![row.essential,row.desirable,row.qualification_requirements,row.experience].some(items => items?.length) && <p className="muted">Separate requirements were not recorded. Refer to the available job description.</p>}

    {row.minimum_years != null && <p>Minimum experience: {row.minimum_years} years</p>}

    <p>Suitability: {row.suitability.score ?? "Unscored"} · {human(row.suitability.status)} · Assessment {human(row.suitability.reason)}. No separate rationale supplied.</p>

  </details>;

}



const PendingApplications = createContext<ReadonlySet<number>>(new Set());



function Discover({ data, applications, date, setDate, verification, setVerification, arrangement, setArrangement, query, setQuery, now, send }: {

  data: Projection; applications: Map<number, Application>; date: Dates; setDate: (value: Dates) => void; verification: Verification; setVerification: (value: Verification) => void; arrangement: WorkArrangement; setArrangement: (value: WorkArrangement) => void; query: string; setQuery: (value: string) => void; now: number; send: SendCommand;

}) {

  const pending = useContext(PendingApplications);

  const [listingReset, setListingReset] = useState(0);

  const [page, setPage] = useState(1);

  const [sort, setSort] = useState("newest");

  useEffect(() => setPage(1), [date, verification, arrangement, query, sort]);

  const matches = data.vacancies.filter(row => {

    const app = applications.get(row.id);

    if (arrangement !== "all" && row.arrangement !== arrangement) return false;

    if (row.availability === "closed" || app && (selectedApplication(app) || app.stage === "closed" || app.submission !== "none")) return false;

    const verified = row.availability === "open" && row.suitability.score !== null;

    if (verification === "verified" && !verified || verification === "unverified" && verified) return false;

    const posting = postingFilter(row, now);

    const age = row.posted_at ? now - Date.parse(row.posted_at) : NaN;

    if (date === "fresh" && posting !== "fresh") return false;

    if (date === "week" && (posting === "unknown" || age > 7 * 86400000)) return false;

    if (date === "older" && (posting === "unknown" || age <= 7 * 86400000)) return false;

    if (date === "unknown" && posting !== "unknown") return false;

    return [row.employer,row.title,row.location].some(value => value?.toLowerCase().includes(query.trim().toLowerCase()));

  });

  matches.sort((a,b) => sort === "fit" ? (b.suitability.score ?? -1) - (a.suitability.score ?? -1) : (b.posted_at ?? "").localeCompare(a.posted_at ?? ""));

  const pages = Math.max(1, Math.ceil(matches.length / 20));

  const currentPage = Math.min(page, pages);

  const clearFilters = () => { setQuery(""); setDate("all"); setVerification("all"); setArrangement("all"); setSort("newest"); setPage(1); };
  const filtered = Boolean(query || date !== "all" || verification !== "all" || arrangement !== "all");
  return <>
    <section className="opportunity-controls" aria-label="Find opportunities">
      <div className="opportunity-search-row">
        <label>Search opportunities<input type="search" value={query} onChange={event => setQuery(event.target.value)} placeholder="Job title, company or location" /></label>
        <label>Sort by<select value={sort} onChange={event => setSort(event.target.value)}><option value="newest">Newest first</option><option value="fit">Highest suitability</option></select></label>
      </div>
      <div className="opportunity-filter-row">
        <label>Availability check<select value={verification} onChange={event => setVerification(event.target.value as Verification)}><option value="all">All opportunities</option><option value="verified">Verified open opportunities</option><option value="unverified">Unverified or incomplete</option></select></label>
        <label>Posting date<select value={date} onChange={event => setDate(event.target.value as Dates)}><option value="all">Any date</option><option value="fresh">Last 24 hours</option><option value="week">Last 7 days</option><option value="older">More than 7 days ago</option><option value="unknown">Date unavailable</option></select></label>
        <label>Working arrangement<select value={arrangement} onChange={event => setArrangement(event.target.value as WorkArrangement)}><option value="all">All arrangements</option><option value="onsite">Onsite</option><option value="remote">Remote</option><option value="hybrid">Hybrid</option></select></label>
      </div>
      <div className="opportunity-control-footer"><p>Closed jobs are excluded. Unknown availability still needs an employer check.</p>{filtered && <button type="button" className="text-button" onClick={clearFilters}>Clear filters</button>}</div>
    </section>
    <details className="opportunity-source-note"><summary>Discovery: {human(data.health.discovery_status)} · Preferences and import details</summary><p>Latest import: {dateLabel(data.health.discovery_last_attempt)}. Last complete import: {dateLabel(data.health.discovery_last_success)}.</p><p>Salary floor £{data.preferences.salary_floor_gbp.toLocaleString("en-GB")} per year · <a href="#settings">Candidate preferences</a></p></details>
    <div className="opportunity-results"><p role="status">{matches.length ? `Showing ${(currentPage - 1) * 20 + 1}–${Math.min(currentPage * 20, matches.length)} of ${matches.length} opportunities` : "0 opportunities"}</p>{matches.length > 0 && <button className="text-button" type="button" onClick={() => setListingReset(value => value + 1)}>Collapse all details</button>}</div>
    {!matches.length && <div className="applied-empty"><h2>No matching opportunities</h2><p>Try a different search or clear the filters. Connection problems are reported separately above.</p>{filtered && <button type="button" className="button" onClick={clearFilters}>Clear filters</button>}</div>}
    <div className="opportunity-list">{matches.slice((currentPage - 1) * 20, currentPage * 20).map(row => <article className="opportunity-card" key={row.id + "-" + listingReset}>
      <details className="record opportunity-record">
        <summary><Role vacancy={row} /><span className="pill">{row.suitability.score === null ? "Fit unavailable" : (row.suitability.status === "provisional" ? "Provisional fit " : "Fit ") + row.suitability.score + "/100"}</span>
          <span className="opportunity-metadata"><span>{row.location || "Location unavailable"}</span><span>{row.arrangement ? human(row.arrangement) : "Arrangement unavailable"}</span><span>{salaryLabel(row.salary)}</span><span>Posted {dateLabel(row.posted_at)}</span></span>
          <span className="opportunity-details-label">Job details</span>
        </summary>
        <div className="record-body"><VacancyDetails row={row} application={applications.get(row.id)} /></div>
      </details>
      <div className="opportunity-card-footer"><span className={`opportunity-availability availability-${row.availability}`}>{row.availability === "open" ? "Open" : "Availability unknown"}</span><div className="opportunity-actions">

            {applications.get(row.id)?.cv ? <a className="button accent" href={"#review/" + applications.get(row.id)!.id}>Review Application</a> : applications.get(row.id)?.submission === "confirmed" || applications.get(row.id)?.history.status === "previously_submitted" ? <a className="button" href="#history">View applied jobs</a> : ["queued", "awaiting_claim", "awaiting_worker", "processing", "backoff"].includes(applications.get(row.id)?.preparation ?? "") ? <p role="status">Preparation in progress: {human(applications.get(row.id)!.preparation!)} · <a href={"#pipeline/" + applications.get(row.id)!.id}>View progress</a></p> : applications.get(row.id)?.stage === "closed" ? <p className="muted">Closed or declined. Existing records are retained.</p> : <>

              <button className="button accent" disabled={pending.has(applications.get(row.id)?.id ?? 0)} onClick={event => { event.preventDefault(); if (window.confirm("Authorise private CV preparation for this vacancy using your existing approved evidence? This does not authorise submission.")) void send("interested", applications.get(row.id)?.id ?? 0, { source_id: row.source_id }); }}>Interested</button>

              <button className="button" disabled={pending.has(applications.get(row.id)?.id ?? 0)} onClick={event => { event.preventDefault(); void send("decline", applications.get(row.id)?.id ?? 0, { source_id: row.source_id, expected_state: applications.get(row.id)?.stage ?? "not_added" }); }}>Skip</button>

            </>}

          </div></div>
    </article>)}</div>
    {pages > 1 && <nav className="applied-pagination" aria-label="Opportunity pages"><button className="button" disabled={currentPage === 1} onClick={() => setPage(currentPage - 1)}>Previous</button><span>Page {currentPage} of {pages}</span><button className="button" disabled={currentPage === pages} onClick={() => setPage(currentPage + 1)}>Next</button></nav>}
  </>;
}





function ApplicationDetails({ application, vacancy, sourceId, employerUrl, review, send, receipts }: { application: Application; vacancy: Vacancy; sourceId: string; employerUrl?: string | null; review: boolean; send: SendCommand; receipts: Receipt[] }) {

  const { cv, history } = application;
  const selfService = canOfferSelfService(application, employerUrl, vacancy.availability);
  const selfServicePreview = canPreviewSelfService(application, employerUrl, vacancy.availability);

  const pending = useContext(PendingApplications).has(application.id);

  const blocked = (action: string) => pending || (application.blocked_actions?.includes(action) ?? application.candidate_action_blocked ?? false);





  const answer = (field: NonNullable<Application["fields"]>[number]) => <ScreeningAnswer key={field.id}

    applicationId={application.id} field={field} canEdit={Boolean(application.local_controls)}

    blocked={blocked("answer")} applicationPending={pending} approvalCurrent={application.approval === "current"} receipts={receipts}

    save={(value, remember) => send("local_action", application.id, { values: { action: "answer", token: application.local_controls!.token,

      field: field.id, value, remember: field.can_remember && remember ? "yes" : "no" } })} />;

  return <div className="record-body">

    {application.submission === "none" && <WorkflowTracks application={application} vacancy={vacancy} />}

    {review && <>

      <h3>{application.review_ready ? "Ready for your approval" : "Review requirements"}</h3>

      {cv ? <>

        {cv.pdf_sha256 && <p><a className="button" href={`/api/cv?id=${application.id}&version=${cv.version}`} download>Download tailored CV (PDF)</a></p>}

        {cv.text && <details><summary>Read CV text</summary><div style={{ whiteSpace: "pre-wrap" }}>{cv.text}</div></details>}

        <p>CV version {cv.version} · {human(cv.quality)}</p>

        {cv.document_url && <p><a href={cv.document_url} target="_blank" rel="noopener noreferrer">Open CV in Google Docs (new tab)</a></p>}

        {!cv.document_url && <p className="muted">The Google Docs link is not available.</p>}

        <details><summary>ATS and evidence checks</summary>

        {cv.ats ? <dl className="facts">

          <div><dt>ATS structure</dt><dd>{cv.ats.initial_structure}% to {cv.ats.final_structure}%</dd></div>

          <div><dt>ATS keyword match</dt><dd>{cv.ats.initial_keywords}% to {cv.ats.final_keywords}%</dd></div>

          <div><dt>ATS source</dt><dd>{human(cv.ats.provider)} · {dateLabel(cv.ats.at)}</dd></div>

        </dl> : <p className="muted">ATS checks are not available for this CV version yet.</p>}

        {!!cv.warnings.length && <><h3>Things to note</h3><Items items={cv.warnings.map(human)} empty="" /></>}

        {!!cv.evidence_linked_claims.length && <><h3>Evidence behind your CV</h3><Items items={cv.evidence_linked_claims} empty="" /></>}

        </details>

      </> : <p className="muted">Your tailored CV is not ready yet.</p>}

      {!!application.questions.length && <p>{application.questions.length} {application.questions.length === 1 ? "item needs" : "items need"} your attention below.</p>}

    </>}

    <details><summary>Application status details</summary><dl className="facts">

      <div><dt>Preparation</dt><dd>{application.preparation ? human(application.preparation) : "No worker progress recorded"}</dd></div>

      <div><dt>Eligibility</dt><dd>{human(application.eligibility)}</dd></div>

      <div><dt>Approval</dt><dd>{application.approval === "current" ? "Current approval recorded" : application.approval === "needs_recheck" ? "Approval needs rechecking" : "No current approval"}</dd></div>

      <div><dt>Submission</dt><dd>{application.submission === "none" ? "No submission evidence" : human(application.submission)}</dd></div>

      <div><dt>Application history</dt><dd>{human(history.status)}</dd></div>

    </dl>

    {!!application.blockers.filter(blocker => blocker !== "vacancy_unknown").length && <><h3>System checks needing attention</h3><Items items={[...new Set(application.blockers.filter(blocker => blocker !== "vacancy_unknown").map(human))]} empty="" /></>}

    </details>

    {!!history.outcomes.length && <><h3>Verified recruitment outcomes</h3><Items items={history.outcomes.map(human)} empty="" /></>}

    {!!history.events.length && <details><summary>Recent application events</summary><ul className="items">{history.events.map((event, index) => (

      <li key={index}>{human(event.action)} · {dateLabel(event.at)}</li>

    ))}</ul></details>}

    <section className="actions-panel" aria-label="Candidate actions">

    {pending && <p role="status">Saving your changes. Your draft will stay available until the save is complete.</p>}

    {!pending && receipts.find(r => r.application_id === application.id) && <p role="status">Last action: {String(receipts.find(r => r.application_id === application.id)?.result?.summary || "")}</p>}

    {application.candidate_action_blocked && <p role="status">Your application is being prepared. You can draft answers below, but you will be able to save changes once preparation finishes.</p>}



      {application.review_snapshot?.employer_url && <p><a href={application.review_snapshot.employer_url} target="_blank" rel="noopener noreferrer">Open employer application</a></p>}

      {application.fields?.some(field => savedAnswer(field) || field.requirement === "required") && <section aria-label="Screening answers"><h3>Your answers</h3>{application.fields.filter(field => savedAnswer(field) || field.requirement === "required").map(answer)}</section>}

      <h3>Next step</h3><p>{nextStep(application)}</p>

      {submissionPresentation(application) && <p role="status">{submissionPresentation(application)!.message}</p>}

      {application.submission === "confirmed" && <a className="button" href="#history">View in Applied</a>}

      {canConfirmManualOutcome(application) && <ManualContinuation key={"confirm-" + application.id} confirmationOnly employerUrl={employerUrl || ""} applicationId={application.id} disabled={blocked("history")} recordOutcome={payload => send("history", application.id, payload)} receipts={receipts} />}

      {application.submission === "none" && application.stage !== "closed" && !application.review_ready && application.verification_progress && <div>

        <p>{(application.preparation === "queued" || (!application.cv && application.selected) ? "CV preparation continues from the saved Opportunities details. Employer-page confirmation is not required for this step." : application.verification_progress.message)}</p>
        {!selfServicePreview && application.preparation !== "queued" && employerUrl && <a className="button" href={employerUrl} target="_blank" rel="noopener noreferrer">Open employer job page</a>}
        {!selfServicePreview && application.preparation !== "queued" && <p className="muted">{manualContinuationMessage(application, Boolean(employerUrl))}</p>}

        {application.preparation !== "queued" && application.verification_progress.next_attempt_at && <p className="muted">Next eligible automatic check: {dateLabel(application.verification_progress.next_attempt_at)}</p>}
      </div>}

      {selfServicePreview && !selfService && employerUrl && <section aria-label="Manual application materials">
        <h3>Review your materials for a manual application</h3>
        <p>The form is not verified and your CV still has quality checks outstanding. You can review your CV and check the vacancy now. Review the warnings before using the CV to apply.</p>
        <a className="button" href={employerUrl} target="_blank" rel="noopener noreferrer">Open employer listing</a>
      </section>}
      {selfService && employerUrl && <ManualContinuation key={"self-service-" + application.id} unverifiedForm employerUrl={employerUrl} applicationId={application.id} cvVersion={cv?.version} disabled={blocked("history")} recordOutcome={payload => send("history", application.id, payload)} receipts={receipts} />}

      {application.questions.includes("Confirm whether you previously applied") && <div><p>Have you already applied to this vacancy?</p>

        {(["clear","previously_submitted"] as const).map(status => <button className="button" key={status} disabled={blocked("history")} onClick={() => void send("history", application.id, {status, reference: status === "clear" ? "Candidate confirms no previous application for this vacancy" : "Candidate confirms a previous application for this vacancy"})}>{status === "clear" ? "I haven’t applied" : "I already applied"}</button>)}</div>}



      {cv && application.approval === "needs_recheck" && <p>Review the updated application information. Your previous approval does not cover this snapshot.</p>}



      {application.local_controls && application.pending_attempts?.map(attempt => <section key={attempt}>
        <p>Once you have submitted on the employer website, choose Mark applied.</p>
        <button className="button accent" disabled={blocked("confirm_receipt")} onClick={() => {
          if (window.confirm("Confirm you submitted this application on the employer website.")) void send("local_action", application.id, {values: {action: "confirm_receipt", token: application.local_controls!.token, attempt, confirmation: "candidate_submission", confirmed: "yes"}});
        }}>Mark applied</button>
      </section>)}

      {application.approval === "current" && application.local_controls && application.review_snapshot && <button className="button accent" disabled={blocked("execute")} onClick={() => { if (window.confirm(application.review_snapshot!.manual ? "Reserve a manual submission attempt for these exact approved materials?" : "Authorise employer submission using these exact approved materials?")) void send("local_action", application.id, { values: { action: "execute", token: application.local_controls!.token, review: application.review_snapshot!.fingerprint, manual: application.review_snapshot!.manual ? "yes" : "no" } }); }}>{application.review_snapshot.manual ? "Start approved manual application" : "Authorise and submit application"}</button>}



      {(application.review_ready || (application.approval === "needs_recheck" && application.blockers.length === 1 && application.blockers[0] === "approval_no_longer_current" && !application.questions.length)) && application.cv && application.local_controls && application.review_snapshot && application.approval !== "current" && <button className="button accent" disabled={blocked("approve")} onClick={() => void send("local_action", application.id, {values: {action:"approve", token:application.local_controls!.token, review:application.review_snapshot!.fingerprint, manual:application.review_snapshot!.manual ? "yes":"no"}})}>Approve application</button>}

      {application.questions.includes("Confirm location and working requirements") && application.local_controls && <button className="button" disabled={blocked("location")} onClick={() => void send("local_action",application.id,{values:{action:"location",token:application.local_controls!.token}})}>Confirm location requirements</button>}

      {canRevokeApproval(application) && <button className="button" disabled={blocked("revoke")} onClick={() => void send("revoke", application.id, {})}>Remove approval</button>}

      {application.submission === "none" && application.stage !== "closed" && <button className="button" disabled={blocked("decline")} onClick={() => void send("decline", application.id, {source_id:sourceId, expected_state:application.stage})}>Decline opportunity</button>}

    </section>

  </div>;

}



function ApplicationList({ pairs, review, selected, send, receipts }: { pairs: Pair[]; review: boolean; selected?: string; send: SendCommand; receipts: Receipt[] }) {
  const [query, setQuery] = useState("");
  const [group, setGroup] = useState("all");
  const [page, setPage] = useState(1);
  const groups = ["Ready for review", "CV ready - checks pending", "Needs your answer", "Approved and awaiting submission"];
  const matches = pairs.filter(({ vacancy, application }) =>
    `${vacancy.employer} ${vacancy.title || ""}`.toLowerCase().includes(query.trim().toLowerCase()) &&
    (!review || group === "all" || reviewGroup(application) === group)
  ).sort((a, b) => review ? groups.indexOf(reviewGroup(a.application) || "") - groups.indexOf(reviewGroup(b.application) || "") : 0);
  const pages = Math.max(1, Math.ceil(matches.length / 20));
  const currentPage = Math.min(page, pages);
  const visible = matches.slice((currentPage - 1) * 20, currentPage * 20);
  if (selected) return <div className="stack">{pairs.filter(pair => String(pair.application.id) === selected).map(({ vacancy, application }) => <section className="record" id={"application-" + application.id} key={application.id}><a href={review ? "#review" : "#pipeline"}>Back to list</a><h2 className="role-title-line">{vacancy.employer} · {vacancy.title}<VacancyLink vacancy={vacancy} /></h2><Stage application={application} /><VacancyDetails row={vacancy} application={application} /><ApplicationDetails application={application} vacancy={vacancy} sourceId={vacancy.source_id} employerUrl={sourceLink(application.employer_url, false) || sourceLink(vacancy.verified_destination, false)} review={review || !!application.cv} send={send} receipts={receipts} /></section>)}</div>;
  const row = ({ vacancy, application }: Pair) => <article className="application-summary-row" key={application.id}>
    <div className="application-summary-main"><Role vacancy={vacancy} /><p className="muted">{nextStep(application)}</p></div>
    <div className="application-summary-action"><Stage application={application} /><a className="button" href={"#" + (review ? "review" : "pipeline") + "/" + application.id}>{review ? "Review application" : "View progress"}</a></div>
  </article>;
  return <>
    <div className="application-list-filters">
      <label>Search {review ? "reviews" : "applications"}<input type="search" placeholder="Company or job title" value={query} onChange={event => { setQuery(event.target.value); setPage(1); }} /></label>
      {review && <label>Review status<select value={group} onChange={event => { setGroup(event.target.value); setPage(1); }}><option value="all">All review statuses</option>{groups.map(value => <option key={value} value={value}>{value}</option>)}</select></label>}
    </div>
    <div className="applied-results"><p role="status">{matches.length} of {pairs.length} {review ? "reviews" : "applications"}</p>{(query || group !== "all") && <button type="button" className="text-button" onClick={() => { setQuery(""); setGroup("all"); setPage(1); }}>Clear filters</button>}</div>
    {review ? groups.map(value => { const rows = visible.filter(pair => reviewGroup(pair.application) === value); return rows.length ? <section className="application-list-group" key={value}><h2>{value}</h2><div className="application-summary-list">{rows.map(row)}</div></section> : null; }) : <div className="application-summary-list">{visible.map(row)}</div>}
    {!matches.length && <div className="applied-empty"><h3>No matching {review ? "reviews" : "applications"}</h3><p>Try another company, job title or status.</p></div>}
    {pages > 1 && <nav className="applied-pagination" aria-label={review ? "Review pages" : "Preparing pages"}><button className="button" disabled={currentPage === 1} onClick={() => setPage(currentPage - 1)}>Previous</button><span>Page {currentPage} of {pages}</span><button className="button" disabled={currentPage === pages} onClick={() => setPage(currentPage + 1)}>Next</button></nav>}
  </>;
}

function Settings({ data, send }: { data: Projection; send: SendCommand }) {

  const [salary, setSalary] = useState(String(data.preferences.salary_floor_gbp));

  const [locations, setLocations] = useState(data.preferences.locations.join(", "));

  const [arrangements, setArrangements] = useState(data.preferences.arrangements.join(", "));

  return <div className="grid">

    <Panel title="Candidate preferences">

      <dl className="facts">

        <div><dt>Minimum annual salary</dt><dd>£{data.preferences.salary_floor_gbp.toLocaleString("en-GB")}</dd></div>

        <div><dt>Preferred locations</dt><dd>{data.preferences.locations.join(", ") || "Unavailable"}</dd></div>

        <div><dt>Working arrangements</dt><dd>{data.preferences.arrangements.map(human).join(", ") || "Unavailable"}</dd></div>

      </dl>

      <form className="action-form" onSubmit={(event) => {

        event.preventDefault();

        if (!salary.trim() || !locations.split(",").some(v => v.trim()) || !arrangements.split(",").some(v => v.trim())) return;

        void send("preferences", 0, {

          salary_floor_gbp: Number(salary),

          locations: locations.split(",").map((value) => value.trim()).filter(Boolean),

          arrangements: arrangements.split(",").map((value) => value.trim()).filter(Boolean),

        });

      }}>

        <label>Minimum annual salary (£)<input required type="number" min={0} max={1_000_000} value={salary} onChange={(event) => setSalary(event.target.value)} /></label>

        <label>Preferred locations (comma separated)<input required value={locations} onChange={(event) => setLocations(event.target.value)} /></label>

        <label>Work arrangements (remote, hybrid, onsite)<input required value={arrangements} onChange={(event) => setArrangements(event.target.value)} /></label>

        <button className="button" type="submit">Save candidate preferences</button>

      </form>

      <h3>Recorded qualifications</h3><Items items={data.preferences.qualifications} empty="No verified or self-reported qualifications are available." />

    </Panel>

    <Panel title="Standing preparation permission">

      <p><strong>{human(data.policy.status)}</strong></p>

      <p>Expiry {dateLabel(data.policy.expires_at)}</p>

      <p>{data.policy.application_ids.length} eligible applications in the current scope. Permission covers private preparation.</p>

      {!!data.policy.application_ids.length && <details><summary>View covered applications</summary>

        <ul className="items">{data.policy.application_ids.map((id) => {

          const vacancy = data.vacancies.find((row) => row.id === data.applications.find((app) => app.id === id)?.vacancy_id);

          return <li key={id}><a href={"#pipeline/" + id}>{vacancy?.title || "Application " + id} · {vacancy?.employer}</a></li>;

        })}</ul>

      </details>}

    </Panel>

    <details><summary>System diagnostics</summary>

      <dl className="facts">

        <div><dt>HiringCafe discovery import</dt><dd>{human(data.health.discovery_status)}</dd></div>

        <div><dt>Latest import attempt</dt><dd>{dateLabel(data.health.discovery_last_attempt)}</dd></div>

        <div><dt>Latest complete import</dt><dd>{dateLabel(data.health.discovery_last_success)}</dd></div>

        <div><dt>Preparation worker</dt><dd>{data.health.worker_status === "active_request" ? "Active request reported in this update" : "Live worker health unavailable"}</dd></div>

        <div><dt>Drive and ATS</dt><dd>Registration and assessment evidence appears on each current CV.</dd></div>

        <div><dt>Projection version</dt><dd>{data.version}</dd></div>

      </dl>

    </details>

  </div>;

}



export default function Home() {

  const [location, setLocation] = useState<{ section: Section; selected?: string }>({ section: "overview" });

  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);

  const [failure, setFailure] = useState("");

  const [needsSignIn, setNeedsSignIn] = useState(false);

  const [refresh, requestRefresh] = useState(0);

  const [busy, setBusy] = useState(true);

  const [now, setNow] = useState(0);

  const [date, setDate] = useState<Dates>("all");

  const [verification, setVerification] = useState<Verification>("verified");

  const [query, setQuery] = useState("");

  const [arrangement, setArrangement] = useState<WorkArrangement>("all");

  const [pipeline, setPipeline] = useState("all");

  const [lastCommand, setLastCommand] = useState<{ id: string; action: string; status: string; message?: string } | null>(null);



  const [deliveryRetry, setDeliveryRetry] = useState<{ id: string; action: string; applicationId: number; body: string } | null>(null);

  const commandInFlight = useRef(new Map<number, string>());

  const snapshotTag = useRef<string | null>(null);

  const lastFullRead = useRef(0);

  const [pendingApps, setPendingApps] = useState<ReadonlySet<number>>(new Set());

  const transition = useRef<{id: string; applicationId: number; origin: string; sourceId?: string} | null>(null);

  const acknowledgement = snapshot?.commands.find(r => r.id === transition.current?.id && r.status === "completed");

  const awaitingState = Boolean(acknowledgement && !commandSettled(acknowledgement, snapshot?.projection));

  useEffect(() => {

    if (acknowledgement?.id) requestRefresh(v => v + 1);

  }, [acknowledgement?.id]);

  useEffect(() => {

    function change() { setLocation(currentLocation()); }

    change();

    window.addEventListener("hashchange", change);

    return () => window.removeEventListener("hashchange", change);

  }, []);



  useEffect(() => {

    let active = true;

    let controller: AbortController | undefined;

    async function load() {

      if (controller) return;

      controller = new AbortController();

      const timeout = window.setTimeout(() => controller?.abort(), 10_000);

      setBusy(true);

      try {

        const commandsOnly = commandsOnlyPoll(Boolean(snapshot), Boolean(pendingApps.size || snapshot?.commands.some(r => r.status === "pending")), lastFullRead.current, Date.now());

        const response = await fetch(commandPollUrl(commandsOnly, commandInFlight.current.values()), {

          cache:"no-store", signal:controller.signal,

          headers:!commandsOnly && snapshot && snapshotTag.current ? {"If-None-Match":snapshotTag.current} : {},

        });

        if (response.status === 304) { lastFullRead.current = Date.now(); setFailure(""); return; }

        if (!active) return;

        if (response.status === 401 || response.status === 403) {

          snapshotTag.current = null;

          setSnapshot(null);

          setNeedsSignIn(response.status === 401);

          setFailure(response.status === 401 ? "Owner sign-in is required to view this workspace." : "Owner access is not configured for this preview yet.");

          return;

        }

        if (!response.ok) throw new Error();

        const next: Snapshot & {commands_only?: boolean} = await response.json();

        if (!active) return;

        if (next.commands_only) {

          setSnapshot(current => current ? {...current,commands:next.commands,

            projection:current.projection ? mergeApplicationStates(current.projection,next.commands) : null} : current);

        } else {

          lastFullRead.current = Date.now();

          snapshotTag.current = response.headers.get("ETag");

          setSnapshot(next);

        }

        setNeedsSignIn(false);

        setFailure("");

      } catch {

        if (active) setFailure("The latest update could not be retrieved.");

      } finally {

        clearTimeout(timeout);

        controller = undefined;

        if (active) {

          setNow(Date.now());

          setBusy(false);

        }

      }

    }

    void load();

    const timer = window.setInterval(load, pendingApps.size || snapshot?.commands.some(r => r.status === "pending") ? 500 : 5_000);

    return () => { active = false; controller?.abort(); clearInterval(timer); };

  }, [refresh, Boolean(snapshot), pendingApps.size, Boolean(snapshot?.commands.some(r => r.status === "pending"))]);



  const data = snapshot?.projection ?? null;

  useEffect(() => {

    if (data && location.selected) {

      document.getElementById("application-" + location.selected)?.scrollIntoView({ block: "nearest" });

    }

  }, [Boolean(data), location]);



  const vacancyMap = new Map(data?.vacancies.map((row) => [row.id, row]));

  const pairs: Pair[] = (data?.applications ?? []).flatMap((application) => {

    const vacancy = vacancyMap.get(application.vacancy_id);

    return vacancy ? [{ application, vacancy }] : [];

  }).sort((a, b) => (b.application.priority ?? 0) - (a.application.priority ?? 0)

    || (b.vacancy.suitability.score ?? -1) - (a.vacancy.suitability.score ?? -1));

  const section = location.section;

  const status = data && snapshot?.received_at ? syncState(data.generated_at, snapshot.received_at, now) : null;

  const blockedApps = new Set([

    ...pendingApps,

    ...(snapshot?.commands.filter(row => row.status === "pending" ||

      row.status === "completed" && !commandSettled(row, data)).map(row => row.application_id) ?? []),

  ]);

  const latestReceipt = lastCommand ? snapshot?.commands.find((item) => item.id === lastCommand.id) : undefined;

  const displayedCommand = lastCommand && latestReceipt ? {

    ...lastCommand, status: latestReceipt.status,

    message: typeof latestReceipt.result?.summary === "string" ? latestReceipt.result.summary : lastCommand.message,

  } : lastCommand;

  useEffect(() => {

    let changed = false;

    for (const [appId, id] of commandInFlight.current) {

      const receipt = snapshot?.commands.find(row => row.id === id);

      const settled = commandSettled(receipt, data);

      if (settled) { commandInFlight.current.delete(appId); setDeliveryRetry(current => current?.id === id ? null : current); changed = true; }

    }

    if (changed) setPendingApps(new Set(commandInFlight.current.keys()));

  }, [snapshot, data]);

  function releaseCommand(appId: number) {

    commandInFlight.current.delete(appId);

    setPendingApps(new Set(commandInFlight.current.keys()));

  }

  async function send(action: string, applicationId: number, payload: Record<string, unknown>): Promise<AnswerCommandResult | null> {

    if (!data || !snapshot || !snapshot.received_at || status === "offline"

      || Date.now() - Date.parse(data.generated_at) > 120_000) {

      const result: AnswerCommandResult = { id: "stale-view", status: "rejected", message: "Refresh the latest backend state before making a change. Your draft is retained." };

      setLastCommand({ ...result, action });

      return result;

    }

    if (commandInFlight.current.has(applicationId) || blockedApps.has(applicationId)) return null;

    const id = crypto.randomUUID();

    commandInFlight.current.set(applicationId, id);

    setPendingApps(new Set(commandInFlight.current.keys()));

    transition.current = {id, applicationId, origin: window.location.hash, sourceId: typeof payload.source_id === "string" ? payload.source_id : undefined};

    setLastCommand({ id, action, status: "pending" });

    return deliverCommand({id, action, applicationId, body: JSON.stringify({ id, action, application_id: applicationId, payload, expected_generated_at: data.generated_at })});

  }

  async function deliverCommand(request: {id: string; action: string; applicationId: number; body: string}): Promise<AnswerCommandResult> {

    const {id, action, applicationId} = request;

    setDeliveryRetry(null);

    try {

      const response = await fetch("/api/hq/command", {

        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },

        body: request.body, signal: AbortSignal.timeout(10_000),

      });

      if (response.status >= 500) throw new Error("Delivery acknowledgement unavailable");

      const body = await response.json() as { status?: string; error?: string };

      if (response.status === 202 || response.ok && body.status) {

        const settledStatus = body.status === "completed" ? "completed" : body.status === "rejected" ? "rejected" : body.status === "failed" ? "failed" : "pending";

        setLastCommand({ id, action, status: settledStatus });

        if (["rejected","failed"].includes(settledStatus)) releaseCommand(applicationId);

        requestRefresh((value) => value + 1);

        return { id, status: settledStatus };

      } else {

        releaseCommand(applicationId);

        const result: AnswerCommandResult = { id, status: response.status === 409 ? "rejected" : "failed", message: body.error ?? "The command was not accepted." };

        setLastCommand({ ...result, action });

        return result;

      }

    } catch {

      setDeliveryRetry(request);

      setLastCommand({ id, action, status: "pending", message: "Delivery could not be confirmed. Retry the same request safely below; do not create another application attempt." });

      requestRefresh((value) => value + 1);

      return { id, status: "pending", message: "Acknowledgement is still being checked." };

    }

  }

  const applied = (application: Application) => application.workflow_group === "applied" || application.submission === "confirmed" || application.history.status === "previously_submitted";

  const activePairs = pairs.filter(({ application }) => selectedApplication(application) && !applied(application) && application.stage !== "closed");

  const shownHistory = pairs.filter(({ application }) => applied(application));

  const shownReview = activePairs.filter(p => reviewGroup(p.application));

  const preparing = activePairs.filter(p => !reviewGroup(p.application));

  const shownPipeline = preparing.filter(p => location.selected || pipeline === "all" || p.application.stage === pipeline);

  useEffect(() => {

    const target = transition.current;

    if (!target || !acknowledgement || awaitingState) return;

    const id = target.applicationId || pairs.find(p => p.vacancy.source_id === target.sourceId)?.application.id;

    const route = shownHistory.some(p => p.application.id === id) ? "#history"

      : shownReview.some(p => p.application.id === id) ? "#review/" + id

      : preparing.some(p => p.application.id === id) ? "#pipeline/" + id : "#discover";

    transition.current = null;

    if (window.location.hash === target.origin) window.location.hash = route;

  }, [acknowledgement, awaitingState, shownHistory, shownReview, preparing]);

  return <>

    <a className="skip" href="#main" onClick={(event) => {

      event.preventDefault();

      document.getElementById("main")?.focus();

    }}>Skip to content</a>

    <div className="shell">

      <aside className="sidebar">

        <a className="brand" href="#overview"><span className="brand-mark">A</span><span>AutoApply <strong>HQ 2.0</strong></span></a>

        <nav aria-label="Workspace">

          {navigation.filter((item) => ["discover", "pipeline", "review", "history"].includes(item.key)).map(({ key, label, icon: Icon }) => <a key={key} href={"#" + key} aria-current={section === key ? "page" : undefined}>

            <Icon size={19} aria-hidden="true" />{label}

          </a>)}

        </nav>

        <details className="secondary-navigation"><summary>More</summary><nav aria-label="Workspace tools">

          {navigation.filter((item) => !["discover", "pipeline", "review", "history"].includes(item.key)).map(({ key, label, icon: Icon }) => <a key={key} href={"#" + key} aria-current={section === key ? "page" : undefined}><Icon size={19} aria-hidden="true" />{label}</a>)}

        </nav></details>

      </aside>

      <main id="main" tabIndex={-1}>

        <header className="top"><span><LockKeyhole size={15} aria-hidden="true" /> Private workspace · Candidate-controlled</span>

          <button className="button" disabled={busy} onClick={() => requestRefresh(refresh + 1)}><RefreshCw size={16} aria-hidden="true" />Refresh</button></header>

        <div className="content">

          <h1>{navigation.find((item) => item.key === section)?.label}</h1>

          {(status || failure || !data) && <div className={"sync " + (status === "current" && !failure ? "current" : "")} role="status" aria-live="polite">

            {failure && <strong>{failure} </strong>}

            {needsSignIn && <a href="/signin-with-chatgpt?return_to=%2F" target="_top">Sign in with ChatGPT</a>}

            {status === "offline" && <strong>Source offline. </strong>}

            {status === "stale" && <strong>Last update is stale. </strong>}

            {snapshot?.received_at && <span>Latest successful synchronisation {dateLabel(snapshot.received_at)}.</span>}

            {data && (status !== "current" || failure) && <span> Showing the last verified update.</span>}

            {!snapshot && !failure && "Loading your workspace…"}

            {snapshot && !data && !failure && "No verified update has been received yet. The backend connection still needs verification."}

          </div>}

          {displayedCommand && <div className={"sync " + (displayedCommand.status === "completed" ? "current" : "")} role="status" aria-live="polite">

            <strong>{displayedCommand.status === "pending" ? "Pending" : displayedCommand.status === "completed" ? "Completed" : displayedCommand.status === "rejected" ? "Rejected" : "Failed"}: {human(displayedCommand.action)}.</strong>{" "}

            <span>{displayedCommand.message ?? (displayedCommand.status === "pending" ? "Waiting for authoritative Python backend acknowledgement." : displayedCommand.status === "completed" ? "Confirmed by the backend." : "The backend did not confirm this operation.")}</span>

          </div>}

          {deliveryRetry && <button className="button" onClick={() => void deliverCommand(deliveryRetry)}>Retry acknowledgement safely</button>}

          {awaitingState && <p role="status">Your action was saved. The backend is updating the application and checking its next step. This view will update automatically.</p>}

          <PendingApplications.Provider value={blockedApps}><fieldset disabled={status === "offline" || status === "stale"} style={{border:0,padding:0,margin:0,minWidth:0}}>

          {data && <>

            {section === "overview" && <><div className="workspace-totals">

              <a className="workspace-total" href="#discover"><span>Opportunities</span><strong>{data.vacancies.filter((v) => postingFilter(v, now) === "fresh" && v.availability !== "closed" && v.suitability.score !== null && !pairs.some(p => p.vacancy.id === v.id && (selectedApplication(p.application) || applied(p.application) || p.application.stage === "closed"))).length}</strong><small>Fresh postings · last 24 hours</small></a>

              <a className="workspace-total" href="#review"><span>Review</span><strong>{shownReview.length}</strong><small>{shownReview.filter(p => p.application.review_ready).length} ready for your decision</small></a>

              <a className="workspace-total" href="#pipeline"><span>Preparing</span><strong>{preparing.length}</strong><small>Selected applications</small></a>

              <a className="workspace-total" href="#review"><span>Questions for you</span><strong>{activePairs.filter((p) => p.application.questions.length && (p.application.cv || selectedApplication(p.application))).length}</strong><small>Questions or checks pending</small></a>

              <a className="workspace-total" href="#history"><span>Applied jobs</span><strong>{shownHistory.length}</strong><small>Confirmed application history</small></a>

            </div><div className="workspace-shortcuts"><a className="button accent" href="#discover">Browse opportunities</a><a className="button" href="#review">Open review desk</a><a className="button" href="#pipeline">View applications</a></div></>}

            {section === "discover" && <Discover data={data} applications={new Map(data.applications.map((app) => [app.vacancy_id, app]))} date={date} setDate={setDate} verification={verification} setVerification={setVerification} arrangement={arrangement} setArrangement={setArrangement} query={query} setQuery={setQuery} now={now} send={send} />}

            {section === "review" && (shownReview.length ? <ApplicationList pairs={shownReview} review selected={location.selected} send={send} receipts={snapshot?.commands ?? []} /> : <Panel title="No reviews available"><p>Registered CVs and outstanding candidate requirements will appear here.</p></Panel>)}

            {section === "pipeline" && <>

              <div className="filters"><label>Stage<select value={pipeline} onChange={(event) => setPipeline(event.target.value)}>

                <option value="all">All stages</option>

                {stages.map((stage) => <option key={stage} value={stage}>{stageLabels[stage]}</option>)}

              </select></label></div>

              {shownPipeline.length ? <ApplicationList pairs={shownPipeline} review={false} selected={location.selected} send={send} receipts={snapshot?.commands ?? []} /> :

                <Panel title="No matching applications"><p>Choose another stage to see more of the pipeline.</p></Panel>}

            </>}

            {section === "history" && <AppliedWorkspace pairs={shownHistory} selected={location.selected} receipts={snapshot?.commands ?? []} correct={(application, reason) => send("local_action", application.id, { values: { action: "correct_not_applied", token: application.local_controls!.token, reason, confirmed: "yes" } })} renderDetails={({ vacancy, application }) => <><VacancyDetails row={vacancy} application={application} /><VacancyLink vacancy={vacancy} />{application.cv && <a className="button" href={`/api/cv?id=${application.id}&version=${application.cv.version}`}>Download application CV</a>}</>} />}
            {section === "settings" && <Settings data={data} send={send} />}

          </>}

          </fieldset></PendingApplications.Provider>

        </div>

      </main>

    </div>

  </>;

}

