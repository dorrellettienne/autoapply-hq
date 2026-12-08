"use client";

import { useEffect, useId, useRef, useState } from "react";
import type { Application } from "../lib/hq-read";
import { createAnswerDraft, updateAnswerDraft, type AnswerCommandResult, type AnswerDraft, type AnswerEvent } from "../lib/answer-editor";

type Field = NonNullable<Application["fields"]>[number];
type AnswerReceipt = { id: string; status: string; result?: Record<string, unknown> | null };
const drafts = new Map<string, AnswerDraft>();
const draftListeners = new Map<string, Set<() => void>>();

export function savedAnswer(field: Field): string {
  return typeof field.value === "string" ? field.value : "";
}

export function ScreeningAnswer({ applicationId, field, canEdit, blocked, applicationPending, approvalCurrent, receipts, save }: {
  applicationId: number;
  field: Field;
  canEdit: boolean;
  blocked: boolean;
  applicationPending: boolean;
  approvalCurrent: boolean;
  receipts: AnswerReceipt[];
  save: (value: string, remember: boolean) => Promise<AnswerCommandResult | null>;
}) {
  const key = `${applicationId}:${field.id}`;
  const saved = savedAnswer(field);
  const inputId = useId();
  const [draft, setDraft] = useState(() => drafts.get(key) ?? createAnswerDraft(saved));
  const current = useRef(draft);
  useEffect(() => {
    const listeners = draftListeners.get(key) ?? new Set();
    const update = () => {
      const next = drafts.get(key);
      if (next) { current.current = next; setDraft(next); }
    };
    listeners.add(update);
    draftListeners.set(key, listeners);
    update();
    return () => { listeners.delete(update); if (!listeners.size) draftListeners.delete(key); };
  }, [key]);
  function change(event: AnswerEvent) {
    const next = updateAnswerDraft(drafts.get(key) ?? current.current, event);
    current.current = next;
    drafts.set(key, next);
    setDraft(next);
    draftListeners.get(key)?.forEach(listener => listener());
  }
  const receipt = draft.pending?.id ? receipts.find(item => item.id === draft.pending!.id) : undefined;
  useEffect(() => {
    if (!receipt || !current.current.pending) return;
    if (["rejected", "failed"].includes(receipt.status)) {
      change({ type: "failed", message: typeof receipt.result?.summary === "string" ? receipt.result.summary : "The answer was not saved. Your draft is retained; refresh and try again." });
    } else if (receipt.status === "completed" && !applicationPending) {
      // The parent releases this application's lock only after receipt state is
      // merged or a newer authoritative projection arrives, including normalization.
      change({ type: "confirmed", saved });
    }
  }, [receipt?.id, receipt?.status, applicationPending, saved]);

  async function submit() {
    if (blocked || current.current.pending || !current.current.value.trim()) return;
    const value = current.current.value;
    const remember = current.current.remember;
    change({ type: "submit" });
    try {
      const result = await save(value, remember);
      if (!result || ["failed", "rejected"].includes(result.status)) {
        change({ type: "failed", message: result?.message || "The answer was not accepted. Your draft is retained." });
      } else {
        change({ type: "queued", id: result.id });
      }
    } catch {
      change({ type: "failed", message: "The answer could not be sent. Your draft is retained." });
    }
  }

  if (field.type === "file") {
    const text = typeof field.draft_text === "string" ? field.draft_text : "";
    const pdf = typeof field.draft_pdf_base64 === "string" ? field.draft_pdf_base64 : "";
    return <section className="answer-card" aria-label={field.label}>
      <h4>{field.label.replace(/\s*\*+\s*$/, "")}{field.requirement === "required" ? " *" : ""}</h4>
      <p>This employer requires a cover letter. Your prepared CV is saved.</p>
      {text ? <>
        <p>Your cover letter draft is ready. Review it alongside your CV before approving the application. It has not been submitted.</p>
        <details><summary>Read cover letter draft</summary>
          <div className="cover-letter-document" style={{ fontFamily: "Calibri, Arial, sans-serif", lineHeight: 1.6, maxWidth: "68ch", paddingBlock: "1rem" }}>
            {text.trim().split(/\r?\n\s*\r?\n/).map((paragraph, index) => <p key={index} style={{ whiteSpace: "pre-wrap", margin: "0 0 1em" }}>{paragraph}</p>)}
          </div>
        </details>
        {pdf && <a className="button" download="cover-letter.pdf" href={`data:application/pdf;base64,${pdf}`}>Download cover letter PDF</a>}
      </> : <p>Your cover letter will appear here once drafting and quality checks are complete.</p>}
      <p>Upload the cover letter on the employer website when you apply.</p>
    </section>;
  }
  const choices = field.choices?.length ? field.choices : ["checkbox", "radio"].includes(field.type) ? ["yes", "no"] : null;
  const hasSaved = saved.length > 0;
  const editing = canEdit && (draft.editing || !hasSaved);
  return <section className="answer-card" aria-label={field.label}>
    <div className="answer-heading"><h4>{field.label.replace(/\s*\*+\s*$/, "")}{field.requirement === "required" ? " *" : ""}</h4>
      {canEdit && hasSaved && !editing && <button type="button" className="button" onClick={() => change({ type: "edit", saved })}>Edit answer</button>}
    </div>
    {hasSaved && <p className="answer-value"><span className="muted">Saved answer: </span>{saved}</p>}
    {editing && <form className="action-form answer-editor" onSubmit={event => { event.preventDefault(); void submit(); }}>
      <label htmlFor={inputId}>{hasSaved ? "Your correction" : "Your answer"}
        {choices ? <select id={inputId} required value={draft.value} onChange={event => change({ type: "value", value: event.target.value })}>
          <option value="">Choose an answer</option>
          {draft.value && !choices.includes(draft.value) && <option value={draft.value}>{draft.value} (current answer)</option>}
          {choices.map(choice => <option key={choice} value={choice}>{choice}</option>)}
        </select> : field.type === "textarea" ? <textarea id={inputId} required maxLength={2000} value={draft.value} onChange={event => change({ type: "value", value: event.target.value })} />
          : <input id={inputId} required type={["email", "tel", "number", "url"].includes(field.type) ? field.type : "text"} maxLength={2000} value={draft.value} onChange={event => change({ type: "value", value: event.target.value })} />}
      </label>
      {field.can_remember && <label className="remember-answer"><input type="checkbox" checked={draft.remember} onChange={event => change({ type: "remember", value: event.target.checked })} />Remember this answer for matching questions</label>}
      <div className="actions">
        <button className="button accent" disabled={blocked || Boolean(draft.pending) || !draft.value.trim()}>{draft.pending ? "Saving…" : hasSaved ? "Save changes" : "Save answer"}</button>
        <button type="button" className="button" disabled={Boolean(draft.pending)} onClick={() => change({ type: "cancel", saved })}>{hasSaved ? "Cancel" : "Clear draft"}</button>
      </div>
      {approvalCurrent && <p className="answer-status">Saving a correction removes the current approval. Review the updated application before approving again.</p>}
      {draft.pending && <p className="answer-status" role="status">Saving your answer… Further edits will remain a draft until you save again.</p>}
      {draft.error && <p className="answer-status" role="alert">{draft.error}</p>}
    </form>}
    {draft.notice && <p role="status">{draft.notice}</p>}
  </section>;
}
