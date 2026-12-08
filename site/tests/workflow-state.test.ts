import assert from "node:assert/strict";
import test from "node:test";
import { reviewGroup, canRevokeApproval, nextStep, preparationTrack, verificationTrack } from "../lib/workflow-state";
import { syntheticProjection } from "./fixture";

test("review groups follow actual gates across applications rather than CV presence alone", () => {
  const app = { ...syntheticProjection(Date.now()).applications[0], workflow_group: "review" as const,
    review_group: "Ready for review" as const, questions: [], blockers: [], review_ready: false,
    approval: "none" as const, submission: "none" as const, stage: "system_blocked" as const };
  assert.ok(app.cv);
  assert.equal(reviewGroup(app), "CV ready - checks pending");
  assert.equal(reviewGroup({ ...app, review_ready: true }), "Ready for review");
  assert.equal(reviewGroup({ ...app, questions: ["Required answer"] }), "Needs your answer");
  assert.equal(reviewGroup({ ...app, submission: "uncertain" }), "Needs your answer");
  assert.equal(reviewGroup({ ...app, submission: "confirmed" }), null);
  assert.equal(reviewGroup({ ...app, stage: "closed" }), null);
  assert.equal(reviewGroup({ ...app, approval: "current" }), "Approved and awaiting submission");
  assert.equal(reviewGroup({ ...app, approval: "needs_recheck", blockers: ["approval_no_longer_current"] }), "Ready for review");
  assert.equal(reviewGroup({ ...app, approval: "needs_recheck", blockers: ["approval_no_longer_current", "employer_open_form_unverified"] }), "CV ready - checks pending");
  assert.equal(reviewGroup({ ...app, workflow_group: "preparing", review_group: null, cv: null }), null);
});


test("stale approvals remain revocable, but submissions and closed records do not", () => {
  const app = { ...syntheticProjection(Date.now()).applications[0], submission: "none" as const, stage: "system_blocked" as const };
  for (const approval of ["current", "needs_recheck"] as const) assert.equal(canRevokeApproval({...app, approval}), true);
  assert.equal(canRevokeApproval({...app, approval: "none"}), false);
  assert.equal(canRevokeApproval({...app, approval: "current", submission: "confirmed"}), false);
  assert.equal(canRevokeApproval({...app, approval: "current", stage: "closed"}), false);
});

test("review always explains the next step without equating a CV or draft with readiness", () => {
  const app = { ...syntheticProjection(Date.now()).applications[0], questions: [],
    blockers: [], review_ready: false, approval: "none" as const, submission: "none" as const };
  assert.match(nextStep({ ...app, blockers: ["required_cover_letter_missing"] }), /cover letter is outstanding/);
  assert.match(nextStep({ ...app, review_ready: true }), /Approval does not submit/);
  assert.match(nextStep({ ...app, candidate_action_blocked: true }), /being prepared/);
  assert.match(nextStep({ ...app, submission: "uncertain" }), /Do not submit again/);
  assert.match(nextStep({ ...app, blockers: ["employer_open_form_unverified"] }), /prepared CV alone/);
  assert.ok(nextStep(app));
});

test("preparation and employer verification report independent progress", () => {
  const projection = syntheticProjection(Date.now());
  const app = projection.applications[0];
  const vacancy = projection.vacancies[0];
  const preparing = { ...app, cv: null, preparation: "awaiting_worker", progress: { stage: 2, total: 7, label: "AI context ready", registered: false, ready: false } };
  const unresolved = { ...vacancy, availability: "unknown" as const, verification: { status: "unverified" as const, at: null } };
  assert.equal(preparationTrack(preparing).label, "AI tailoring");
  assert.equal(verificationTrack({ ...preparing, verification_progress: { phase: "research", message: "Finding link", next_attempt_at: null } }, unresolved).label, "Recovering destination");
  assert.equal(verificationTrack({ ...preparing, verification_progress: { phase: "verification", message: "Checking", next_attempt_at: null } }, unresolved).label, "Verifying vacancy");
  assert.equal(verificationTrack({ ...preparing, verification_progress: { phase: "sign_in", message: "Needs sign-in", next_attempt_at: null } }, unresolved).label, "Manual review required");
  assert.equal(verificationTrack({ ...preparing, verification_progress: { phase: "manual_review", message: "Attempts exhausted", next_attempt_at: null } }, unresolved).attention, true);
  assert.equal(verificationTrack(preparing, { ...unresolved, availability: "closed" }).label, "Vacancy unavailable");
  assert.equal(verificationTrack(preparing, { ...unresolved, availability: "open", verification: { status: "employer_form", at: null } }).label, "Verified");
  assert.equal(verificationTrack({ ...preparing, verification_progress: { phase: "verification", message: "Form pending", next_attempt_at: null } }, { ...unresolved, availability: "open", verification: { status: "employer_form", at: null } }).label, "Verifying vacancy");
  assert.equal(verificationTrack({ ...preparing, blockers: ["employer_open_form_unverified"] }, { ...unresolved, availability: "open", verification: { status: "employer_form", at: null } }).label, "Pending");
  assert.equal(preparationTrack({ ...preparing, preparation: "review_required" }).attention, true);
  assert.equal(preparationTrack({ ...app, progress: { stage: 7, total: 7, label: "CV ready", registered: true, ready: true } }).label, "Prepared");
});
