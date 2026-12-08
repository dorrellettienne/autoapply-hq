"use client";

import { useEffect, useState } from "react";
import type { Application } from "@/lib/hq-read";
import type { AnswerCommandResult } from "@/lib/answer-editor";

export type CorrectionReceipt = { id: string; status: string; result?: Record<string, unknown> | null };
export function AppliedCorrection({ application, receipts, correct }: {
  application: Application; receipts: CorrectionReceipt[];
  correct: (application: Application, reason: string) => Promise<AnswerCommandResult | null>;
}) {
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    const receipt = receipts.find(value => value.id === pending);
    if (!receipt || !["completed", "failed", "rejected"].includes(receipt.status)) return;
    setPending(null);
    setMessage(typeof receipt.result?.summary === "string" ? receipt.result.summary : receipt.status === "completed"
      ? "Correction recorded. Waiting for the application list to update."
      : "The correction was not accepted. Refresh and review the current record.");
  }, [receipts, pending]);
  const blocked = sending || Boolean(pending) || !application.local_controls || Boolean(application.candidate_action_blocked)
    || (application.blocked_actions?.includes("correct_not_applied") ?? false);
  return <details className="applied-correction"><summary>Correct a mistaken Applied record</summary>
    <p>Use this only if you did not actually submit this application. It removes the mistaken Applied status, keeps the original history and files, and requires fresh review before any submission. It does not withdraw an application from the employer.</p>
    <form className="action-form" onSubmit={async event => {
      event.preventDefault();
      if (blocked || !confirmed || reason.trim().length < 3) return;
      if (!window.confirm("Confirm you did not submit this application. Remove its Applied status and keep an audit record of this correction?")) return;
      setSending(true); setMessage("");
      try {
        const result = await correct(application, reason.trim());
        if (result && ["pending", "delivery_unconfirmed"].includes(result.status)) {
          setPending(result.id); setMessage("Correction sent. Waiting for backend confirmation; the application stays listed until confirmed.");
        } else setMessage(result?.message || (result?.status === "completed" ? "Correction recorded. Refreshing the application list." : "The correction could not be sent. Please refresh and try again."));
      } catch { setMessage("The correction could not be confirmed. Refresh before trying again."); }
      finally { setSending(false); }
    }}>
      <label>Reason for correction<textarea required minLength={3} maxLength={500} value={reason} disabled={blocked} onChange={event => setReason(event.target.value)} placeholder="For example: I saved this job but did not send an application." /></label>
      <label className="correction-confirm"><input type="checkbox" checked={confirmed} disabled={blocked} onChange={event => setConfirmed(event.target.checked)} />I confirm I did not actually apply to this vacancy.</label>
      <button className="button" type="submit" disabled={blocked || !confirmed || reason.trim().length < 3}>{sending || pending ? "Waiting for confirmation…" : "Mark as not applied"}</button>
    </form>
    {message && <p role="status">{message}</p>}
  </details>;
}
