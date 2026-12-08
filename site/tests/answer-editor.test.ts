import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ScreeningAnswer } from "../components/screening-answer";
import { createAnswerDraft, updateAnswerDraft } from "../lib/answer-editor";

test("required cover attachments expose the draft PDF without a fake answer or approval", () => {
  const markup = renderToStaticMarkup(createElement(ScreeningAnswer, {
    applicationId: 410,
    field: { id: "letter", label: "Cover Letter", type: "file", requirement: "required",
      draft_text: "A supported draft for review.", draft_pdf_base64: "JVBERi0=" },
    canEdit: true, blocked: false, applicationPending: false, approvalCurrent: false,
    receipts: [], save: async () => assert.fail("A file draft must not be saved as an answer"),
  }));
  assert.match(markup, /Download cover letter PDF/);
  assert.match(markup, /A supported draft for review/);
  assert.match(markup, /Upload the cover letter on the employer website/);
  assert.doesNotMatch(markup, /Save answer|Your answer|<input/);
});

test("saved required and optional answers both expose editing without appearing unsaved", () => {
  for (const requirement of ["required", "optional"]) {
    const markup = renderToStaticMarkup(createElement(ScreeningAnswer, {
      applicationId: 700,
      field: { id: requirement, label: "Location", type: "text", requirement, value: "London" },
      canEdit: true, blocked: false, applicationPending: false, approvalCurrent: false,
      receipts: [], save: async () => assert.fail("Rendering must not save an answer"),
    }));
    assert.match(markup, /Saved answer: /);
    assert.match(markup, /London/);
    assert.match(markup, /Edit answer/);
    assert.doesNotMatch(markup, /Saving|Save changes|<form/);
  }
});

test("a correction starts from the saved answer and Cancel restores the current authoritative answer", () => {
  let draft = updateAnswerDraft(createAnswerDraft("Old answer"), { type: "edit", saved: "Current answer" });
  assert.equal(draft.value, "Current answer");
  draft = updateAnswerDraft(draft, { type: "value", value: "Correction" });
  // Re-renders and unrelated refreshes cannot replace an open draft.
  assert.equal(updateAnswerDraft(draft, { type: "edit", saved: "Another update" }).value, "Correction");
  const cancelled = updateAnswerDraft(draft, { type: "cancel", saved: "Another update" });
  assert.equal(cancelled.value, "Another update");
  assert.equal(cancelled.editing, false);
  assert.equal(cancelled.pending, null);
});

test("queueing is pending, and only confirmation adopts a normalised backend value", () => {
  let draft = updateAnswerDraft(createAnswerDraft("London"), { type: "edit", saved: "London" });
  draft = updateAnswerDraft(draft, { type: "value", value: "  Remote UK  " });
  draft = updateAnswerDraft(draft, { type: "submit" });
  assert.equal(draft.pending?.value, "  Remote UK  ");
  assert.equal(draft.notice, null);
  draft = updateAnswerDraft(draft, { type: "queued", id: "exact-command" });
  assert.equal(draft.pending?.id, "exact-command");
  assert.equal(draft.notice, null);
  assert.equal(updateAnswerDraft(draft, { type: "cancel", saved: "London" }), draft);
  const confirmed = updateAnswerDraft(draft, { type: "confirmed", saved: "Remote UK" });
  assert.equal(confirmed.value, "Remote UK");
  assert.equal(confirmed.pending, null);
  assert.equal(confirmed.editing, false);
  assert.equal(confirmed.notice, "Answer saved.");
});

test("an arriving confirmation preserves further edits instead of silently overwriting them", () => {
  let draft = updateAnswerDraft(createAnswerDraft(""), { type: "value", value: "First correction" });
  draft = updateAnswerDraft(draft, { type: "submit" });
  draft = updateAnswerDraft(draft, { type: "queued", id: "exact-command" });
  draft = updateAnswerDraft(draft, { type: "value", value: "Further correction" });
  const confirmed = updateAnswerDraft(draft, { type: "confirmed", saved: "First correction" });
  assert.equal(confirmed.value, "Further correction");
  assert.equal(confirmed.editing, true);
  assert.equal(confirmed.pending, null);
  assert.match(confirmed.notice!, /further changes are still a draft/);
});

test("stale or rejected saves retain the candidate draft for a retry", () => {
  let draft = updateAnswerDraft(createAnswerDraft(""), { type: "value", value: "Candidate correction" });
  draft = updateAnswerDraft(draft, { type: "remember", value: true });
  draft = updateAnswerDraft(draft, { type: "submit" });
  draft = updateAnswerDraft(draft, { type: "failed", message: "The answer token changed. Refresh and try again." });
  assert.equal(draft.value, "Candidate correction");
  assert.equal(draft.remember, true);
  assert.equal(draft.editing, true);
  assert.equal(draft.pending, null);
  assert.match(draft.error!, /token changed/);
  assert.equal(draft.notice, null);
});
