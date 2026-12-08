"use client";

import { useState } from "react";
import { manualOutcome } from "../lib/manual-continuation";
import type { AnswerCommandResult } from "../lib/answer-editor";

export function ManualContinuation({ employerUrl, applicationId, cvVersion, disabled = false, recordOutcome, receipts, confirmationOnly = false, unverifiedForm = false }: {
  confirmationOnly?: boolean; unverifiedForm?: boolean; employerUrl: string; applicationId: number; cvVersion?: number; disabled?: boolean;
  recordOutcome: (payload: { status: string; reference: string }) => Promise<AnswerCommandResult | null>;
  receipts: Array<{ id: string; status: string; result?: Record<string, unknown> | null }>;
}) {
  const [continuing, setContinuing] = useState(confirmationOnly);
  const [status, setStatus] = useState(confirmationOnly ? "previously_submitted" : "");
  const [reference, setReference] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [requestId, setRequestId] = useState<string | null>(null);
  const receipt = receipts.find(item => item.id === requestId);
  const feedback = receipt && ["rejected", "failed"].includes(receipt.status)
    ? "Outcome was not recorded. Check the action result above, then retry with your retained details."
    : receipt?.status === "completed" ? "Outcome recorded." : notice;
  const outcome = manualOutcome(status, reference, confirmed);
  if (!continuing) return <button className="button" disabled={disabled}
    onClick={() => setContinuing(true)}>{unverifiedForm ? "Apply yourself" : "Continue manually"}</button>;
  return <section aria-label="Manual application">
    {!confirmationOnly && <>
    <h3>Continue on the employer website</h3>
    <p>You can apply on the employer website while AutoApply continues checking access. Automatic submission remains unavailable until those checks pass.</p>
    <ol>
      <li>Review your CV and saved answers on this page.</li>
      <li>Open the employer website{unverifiedForm ? ", confirm the job title and vacancy reference before uploading anything, then complete the form yourself" : " and complete any sign-in, questions and uploads yourself"}.</li>
      <li>Submit when you are ready, then return here and choose Mark applied.</li>
    </ol>
    {cvVersion && <p><a className="button" href={`/api/cv?id=${applicationId}&version=${cvVersion}`}>Download prepared CV</a></p>}
    <p><a className="button" href={employerUrl} target="_blank" rel="noopener noreferrer">Open employer website</a></p>
    <p className="muted">Opening the employer website does not approve, submit or mark this application as applied.</p>
    </>}
    <form className="action-form" onSubmit={async event => {
      event.preventDefault();
      if (!outcome || disabled || saving) return;
      setSaving(true);
      try {
        const result = await recordOutcome(outcome);
        setRequestId(result?.id ?? null);
        setNotice(result?.status === "pending" ? "Saving your submission status…"
          : result?.status === "completed" ? "Outcome recorded."
          : result?.message || "Outcome was not saved. Check the action result and retry.");
      } catch { setNotice("Outcome was not saved. Please retry."); }
      finally { setSaving(false); }
    }}>
      <h3>{confirmationOnly ? "Mark applied" : "After you submit"}</h3>
      <label>Submission outcome<select value={status} onChange={event => setStatus(event.target.value)} disabled={disabled || saving}>
        <option value="">Choose what actually happened</option>
        <option value="previously_submitted">I submitted this application</option>
        {!confirmationOnly && <option value="submission_unverified">I attempted submission but cannot confirm the result</option>}
      </select></label>
      <label>Notes (optional when marking as applied)<textarea value={reference} maxLength={400} onChange={event => setReference(event.target.value)} disabled={disabled || saving} /></label>
      <label><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} disabled={disabled || saving} />I confirm this describes my actual submission, not just opening or filling the form.</label>
      <button className="button" disabled={!outcome || disabled || saving}>{status === "previously_submitted" ? "Mark applied" : "Record submission outcome"}</button>
      <p className="muted">An uncertain result blocks another automatic submission until resolved. Recording an outcome does not send anything to the employer.</p>
      {feedback && <p role="status">{feedback}</p>}
    </form>
    {!confirmationOnly && <button className="button" onClick={() => setContinuing(false)}>Back to application review</button>}
  </section>;
}
