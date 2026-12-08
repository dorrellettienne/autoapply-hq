import type { Application, Vacancy } from "./hq-read";

export function preparationTrack(a: Application) {
  const stage = a.progress?.stage ?? 0;
  if (a.progress?.ready && a.cv) return { step: 5, label: "Prepared", attention: false };
  if (["expired", "review_required", "retry_exhausted", "blocked", "error", "worker_unverified"].includes(a.preparation ?? ""))
    return { step: Math.max(1, Math.min(4, stage)), label: "Preparation needs attention", attention: true };
  if (stage >= 4 || a.cv) return { step: 4, label: "ATS and quality checks", attention: false };
  if (stage >= 3) return { step: 3, label: "Document generation", attention: false };
  if (stage >= 2 || ["awaiting_worker", "processing"].includes(a.preparation ?? ""))
    return { step: 2, label: "AI tailoring", attention: false };
  return { step: 1, label: "Queued", attention: false };
}

export function verificationTrack(a: Application, vacancy: Vacancy) {
  if (vacancy.availability === "closed" || a.blockers.includes("vacancy_closed"))
    return { step: 6, label: "Vacancy unavailable", attention: true };
  const phase = a.verification_progress?.phase;
  if (["manual_review", "duplicate_review", "sign_in", "access_restricted", "access_check", "identity_mismatch"].includes(phase ?? ""))
    return { step: 5, label: "Manual review required", attention: true };
  if (["verification", "availability_check", "navigation_retry", "rate_limited"].includes(phase ?? ""))
    return { step: 3, label: "Verifying vacancy", attention: false };
  if (phase === "research") return { step: 2, label: "Recovering destination", attention: false };
  if (vacancy.availability === "open" && vacancy.verification.status === "employer_form"
    && !a.blockers.some(code => ["employer_open_form_unverified", "application_fields_unverified", "automatic_submission_compatibility_unverified"].includes(code)))
    return { step: 4, label: "Verified", attention: false };
  return { step: 1, label: "Pending", attention: false };
}

export function reviewGroup(a: Application) {
  if (a.submission === "confirmed" || a.stage === "closed") return null;
  if (a.submission === "uncertain" || a.questions.length) return "Needs your answer";
  if (a.approval === "current") return "Approved and awaiting submission";
  const reapprovalOnly = a.approval === "needs_recheck" && a.blockers.length > 0
    && a.blockers.every(code => code === "approval_no_longer_current");
  if (a.review_ready || a.cv && reapprovalOnly) return "Ready for review";
  if (a.workflow_group === "review" && a.review_group === "Ready for review" && a.cv) return "CV ready - checks pending";
  return a.workflow_group ? a.review_group : null;
}

export function canRevokeApproval(a: Application): boolean {
  return a.submission === "none" && a.stage !== "closed" && a.approval !== "none";
}

export function nextStep(a: Application): string {
  if (a.submission === "confirmed") return "Your application is recorded as submitted. Employer responses appear in Applied.";
  if (a.submission === "uncertain") return "If you submitted on the employer website, choose Mark applied below. Do not submit again; an employer receipt is not required.";
  if (a.stage === "closed") return "This opportunity is closed; no further preparation or submission is scheduled.";
  if (a.candidate_action_blocked) return "Your application is being prepared. You can edit or approve it once preparation finishes.";
  if (a.questions.length) return "Complete the required answers in this application. Saved answers stay available while other checks continue.";
  if (a.blockers.includes("required_cover_letter_missing")) return "A required cover letter is outstanding. It will appear here once drafting and quality checks are complete.";
  if (a.approval === "current") return a.review_snapshot?.manual
    ? "Open the employer website below, submit your approved CV and answers, then choose Mark applied."
    : "Your CV and answers are approved. Choose Authorise and submit application below when you are ready.";
  if (a.review_ready) return "Review your CV, cover letter (if required) and answers, then choose Approve application. Approval does not submit your application.";
  if (a.preparation === "queued" || (!a.cv && a.selected)) return `${a.progress?.label || "Queued for the AI worker"}. CV preparation uses the saved vacancy details; employer-page checks do not pause it.`;
  if (a.verification_progress) return [a.progress?.label, a.verification_progress.message].filter(Boolean).join(". ");
  if (a.blockers.length) return "Some application checks still need attention before approval. Follow the instructions above; a prepared CV alone does not clear those checks.";
  return "Preparation is still in progress. The current checkpoint in the application will update when the next step completes.";
}
