import assert from "node:assert/strict";
import test from "node:test";
import { canContinueManually, canConfirmManualOutcome, canOfferSelfService, canPreviewSelfService, manualOutcome, submissionPresentation, manualContinuationMessage } from "../lib/manual-continuation";
import { syntheticProjection } from "./fixture";

test("manual continuation preserves worker, history and approval boundaries", () => {
  const base = { ...syntheticProjection(Date.now()).applications[0], submission: "none" as const,
    stage: "ready_for_review" as const, approval: "current" as const, review_ready: true,
    candidate_action_blocked: false, blocked_actions: [], blockers: [], verification_progress: undefined };
  assert.equal(canContinueManually(base), true);
  for (const patch of [
    { submission: "uncertain" as const }, { submission: "confirmed" as const },
    { stage: "closed" as const }, { approval: "none" as const },
    { approval: "needs_recheck" as const }, { review_ready: false },
    { verification_progress: { phase: "verification", message: "Checking", next_attempt_at: null } },
    { blockers: ["application_fields_unverified"] }, { candidate_action_blocked: true },
    { blocked_actions: ["execute"] }, { blockers: ["history_duplicate_review"] },
    { blockers: ["identity_collision"] }, { blockers: ["submission_history_unknown"] },
  ]) assert.equal(canContinueManually({ ...base, ...patch }), false);
});

test("recording a manual outcome requires explicit submission confirmation, with optional notes for applied", () => {
  assert.equal(manualOutcome("previously_submitted", "receipt-123", false), null);
  assert.equal(manualOutcome("previously_submitted", "   ", true)?.status, "previously_submitted");
  assert.equal(manualOutcome("submission_unverified", "   ", true), null);
  assert.equal(manualOutcome("clear", "receipt-123", true), null);
  assert.equal(manualOutcome("previously_submitted", "x".repeat(401), true), null);
  assert.deepEqual(manualOutcome("previously_submitted", " receipt-123 ", true), {
    status: "previously_submitted", reference: "Candidate reports manual application: receipt-123",
  });
  assert.equal(manualOutcome("submission_unverified", "No confirmation after clicking submit", true)?.status, "submission_unverified");
});


test("saved manual outcomes replace preparation messages and receipt state immediately", async () => {
  const { mergeApplicationStates } = await import("../lib/hq-read");
  const now = Date.now();
  const original = syntheticProjection(now);
  const app = original.applications[0];
  const vacancy = original.vacancies.find(v => v.id === app.vacancy_id)!;
  let projection = original;
  for (const [index, submission] of (["uncertain", "confirmed"] as const).entries()) {
    const receipt = { id: `outcome-${index}`, status: "completed", result: { application_state: {
      generated_at: new Date(now + (index + 1) * 1000).toISOString(), vacancy,
      application: { ...app, submission, stage: submission === "confirmed" ? "confirmed_submission" : "submission_uncertain" },
    } } };
    projection = mergeApplicationStates(projection, [receipt]);
    const current = projection.applications[0];
    assert.equal(current.acknowledged_command_id, receipt.id);
    assert.equal(current.submission, submission);
    assert.equal(canContinueManually(current), false);
    assert.match(submissionPresentation(current)!.message, submission === "confirmed" ? /View it in Applied/ : /Do not submit again/);
    assert.doesNotMatch(submissionPresentation(current)!.label, /CV|waiting|prepar/i);
  }
  assert.equal(submissionPresentation({ ...app, submission: "confirmed" })?.label, "Applied");
  assert.equal(submissionPresentation({ ...app, submission: "none" }), null);
});


test("manual confirmation uses authoritative submission blockers, not the derived history outcome", () => {
  const app = { ...syntheticProjection(Date.now()).applications[0], submission: "uncertain" as const,
    history: { status: "manual_review_required", outcomes: [], events: [] },
    blockers: ["history_duplicate_review", "submission_history_submission_unverified"], pending_attempts: [] };
  assert.equal(canConfirmManualOutcome(app), true);
  assert.equal(canConfirmManualOutcome({ ...app, pending_attempts: ["existing-attempt"] }), false);
  assert.equal(canConfirmManualOutcome({ ...app, submission: "confirmed" }), false);
  assert.equal(canConfirmManualOutcome({ ...app, blockers: [] }), false);
});


test("candidate-operated handoff is separate from approval and fails closed on unrelated blockers", () => {
  const base = { ...syntheticProjection(Date.now()).applications[0], submission: "none" as const,
    stage: "system_blocked" as const, approval: "none" as const, review_ready: false,
    questions: [], candidate_action_blocked: false, blocked_actions: [],
    blockers: ["application_fields_unverified", "automatic_submission_compatibility_unverified"],
    verification_progress: { phase: "rate_limited", message: "Cooldown", next_attempt_at: null } };
  const url = "https://careers.example.com/jobs/42";
  assert.equal(canOfferSelfService(base, url, "open"), true);
  const stale = { ...base, cv: { ...base.cv!, quality: "assessment_stale" },
    blockers: [...base.blockers, "materials_quality_not_current"] };
  assert.equal(canPreviewSelfService(stale, url, "open"), true);
  assert.equal(canOfferSelfService(stale, url, "open"), false);
  assert.equal(canPreviewSelfService({ ...stale, blockers: ["history_duplicate_review"] }, url, "open"), false);
  assert.equal(canContinueManually(base), false);
  assert.equal(canOfferSelfService(base, null, "open"), false);
  assert.equal(canOfferSelfService(base, url, "closed"), false);
  for (const patch of [
    { cv: null }, { cv: { ...base.cv!, quality: "assessment_stale" } },
    { cv: { ...base.cv!, blockers: ["evidence_missing"] } },
    { questions: ["Confirm whether you previously applied"] },
    { blockers: ["submission_history_unknown"] }, { blockers: ["history_duplicate_review"] },
    { blockers: ["required_cover_letter_missing"] }, { pending_attempts: ["existing"] },
    { verification_progress: { ...base.verification_progress, phase: "identity_mismatch" } },
    { verification_progress: { ...base.verification_progress, phase: "manual_review" } },
    { submission: "uncertain" as const }, { approval: "current" as const },
  ]) assert.equal(canOfferSelfService({ ...base, ...patch }, url, "open"), false);
});

test("manual instructions never promise an unavailable button", () => {
  const app = { ...syntheticProjection(Date.now()).applications[0], submission: "none" as const,
    stage: "system_blocked" as const, approval: "none" as const, blockers: [], blocked_actions: [], candidate_action_blocked: false };
  assert.match(manualContinuationMessage(app, true), /requires completed verification/);
  assert.match(manualContinuationMessage(app, false), /link is not available/);
  assert.match(manualContinuationMessage({...app, approval: "needs_recheck"}, true), /requires completed verification/);
  assert.doesNotMatch(manualContinuationMessage({...app, candidate_action_blocked: true}, true), /choose Continue manually/);
});
