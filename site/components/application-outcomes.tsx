"use client";

import { useEffect, useState, type FormEvent } from "react";

const outcomeLabels = {
  acknowledged: "Application acknowledged",
  assessment: "Assessment or task",
  interview: "Interview",
  offer: "Offer received",
  hired: "Hired",
  rejected: "Rejected",
  withdrawn: "Withdrawn",
  other: "Other update",
} as const;

type OutcomeType = keyof typeof outcomeLabels;
export type Outcome = { id: string; applicationId: number; outcome: OutcomeType; outcomeDate: string; notes: string; createdAt: string };

function today() {
  const date = new Date();
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function formattedDate(value: string) {
  const date = new Date(`${value}T12:00:00`);
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium" }).format(date);
}

export function ApplicationOutcomes({ applicationId, onChange }: { applicationId: number; onChange?: (applicationId: number, records: Outcome[]) => void }) {
  const [records, setRecords] = useState<Outcome[]>([]);
  const [outcome, setOutcome] = useState<OutcomeType>("acknowledged");
  const [outcomeDate, setOutcomeDate] = useState(today);
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  async function load() {
    try {
      const response = await fetch(`/api/outcomes?application_id=${applicationId}`, { cache: "no-store" });
      const body = await response.json() as { outcomes?: Outcome[]; error?: string };
      if (!response.ok) throw new Error(body.error || "Outcomes could not be loaded.");
      setRecords(body.outcomes ?? []);
      onChange?.(applicationId, body.outcomes ?? []);
      setMessage("");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Outcomes could not be loaded.");
    }
  }

  useEffect(() => { void load(); }, [applicationId]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setMessage("");
    try {
      const response = await fetch("/api/outcomes", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ application_id: applicationId, outcome, outcome_date: outcomeDate, notes }) });
      const body = await response.json() as { error?: string };
      if (!response.ok) throw new Error(body.error || "Outcome could not be saved.");
      setNotes("");
      setOutcome("acknowledged");
      setOutcomeDate(today());
      await load();
      setMessage("Outcome saved.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Outcome could not be saved.");
    } finally { setBusy(false); }
  }

  async function remove(id: string) {
    setBusy(true);
    setMessage("");
    try {
      const response = await fetch(`/api/outcomes?application_id=${applicationId}&id=${id}`, { method: "DELETE" });
      const body = await response.json() as { error?: string };
      if (!response.ok) throw new Error(body.error || "Outcome could not be removed.");
      await load();
      setMessage("Outcome removed.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Outcome could not be removed.");
    } finally { setBusy(false); }
  }

  return <section id={`outcome-tracker-${applicationId}`} className="outcome-tracker" aria-label="Application outcomes" tabIndex={-1}>
    <h3>Log an outcome</h3>
    <p className="muted">Keep a dated record of replies and recruitment steps. These notes are private to your AutoApply workspace.</p>
    {records.length > 0 && <ol className="outcome-list">{records.map(record => <li key={record.id}>
      <div><strong>{outcomeLabels[record.outcome]}</strong><span>{formattedDate(record.outcomeDate)}</span></div>
      {record.notes && <p>{record.notes}</p>}
      <button type="button" className="text-button" disabled={busy} onClick={() => void remove(record.id)}>Remove</button>
    </li>)}</ol>}
    <form className="action-form outcome-form" onSubmit={save}>
      <label>Update<select value={outcome} onChange={event => setOutcome(event.target.value as OutcomeType)}>
        {Object.entries(outcomeLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      <label>Date<input required type="date" value={outcomeDate} onChange={event => setOutcomeDate(event.target.value)} /></label>
      <label>Notes<textarea maxLength={1500} value={notes} onChange={event => setNotes(event.target.value)} placeholder="Optional details, such as feedback or a next step" /></label>
      <button className="button accent" type="submit" disabled={busy || !outcomeDate}>{busy ? "Saving…" : "Add update"}</button>
    </form>
    {message && <p role="status" className="outcome-message">{message}</p>}
  </section>;
}
