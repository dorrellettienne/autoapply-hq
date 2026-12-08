import type { Application } from "./hq-read";

export function canContinueManually(application: Application): boolean {
  return application.submission === "none"
    && application.stage !== "closed"
    && application.approval === "current"
    && application.review_ready
    && !application.verification_progress
    && !application.blockers.length
    && !application.candidate_action_blocked
    && !(application.blocked_actions?.length)
    && !application.blockers.some(code => code.includes("history_duplicate")
      || code.includes("identity_collision") || code.startsWith("submission_history_"));
}

const selfServicePhases = new Set([
  "verification", "availability_check", "navigation_retry", "access_check",
  "access_restricted", "rate_limited", "sign_in",
]);
const formOnlyBlockers = new Set([
  "vacancy_unknown", "employer_open_form_unverified", "application_fields_unverified",
  "automatic_submission_compatibility_unverified",
]);

const qualityReviewBlockers = new Set([
  "materials_quality_not_current", "quality_assessment_no_longer_current",
]);

// This is a link and an explicit candidate outcome, never an approval or execution route.
export function canPreviewSelfService(application: Application, employerUrl: string | null | undefined,
  availability: string): boolean {
  return Boolean(employerUrl)
    && availability !== "closed"
    && application.submission === "none"
    && application.stage !== "closed"
    && application.approval === "none"
    && !(application.pending_attempts?.length)
    && !application.candidate_action_blocked
    && !(application.blocked_actions?.length)
    && !application.questions.length
    && Boolean(application.cv)
    && selfServicePhases.has(application.verification_progress?.phase ?? "")
    && application.blockers.every(code => formOnlyBlockers.has(code) || qualityReviewBlockers.has(code));
}

export function canOfferSelfService(application: Application, employerUrl: string | null | undefined,
  availability: string): boolean {
  return canPreviewSelfService(application, employerUrl, availability)
    && ["passed", "passed_with_warnings"].includes(application.cv?.quality ?? "")
    && !application.cv?.blockers.length
    && application.blockers.every(code => formOnlyBlockers.has(code));
}

export function manualOutcome(status: string, reference: string, confirmed: boolean) {
  const evidence = reference.trim();
  if (!confirmed || !["previously_submitted", "submission_unverified"].includes(status)
    || status === "submission_unverified" && !evidence || evidence.length > 400) return null;
  return { status, reference: `Candidate reports manual application: ${evidence || "Candidate confirms submitting this application on the employer website"}` };
}

export function submissionPresentation(application: Application) {
  if (application.submission === "confirmed") return {
    label: "Applied",
    message: "Your submission is recorded. View it in Applied. No further preparation or submission is needed.",
  };
  if (application.submission === "uncertain") return {
    label: "Record your application",
    message: "Your submission attempt is saved. Do not submit again. If you submitted on the employer website, choose Mark applied below; no employer receipt is required.",
  };
  return null;
}

export function canConfirmManualOutcome(application: Application): boolean {
  return application.submission === "uncertain"
    && !(application.pending_attempts?.length)
    && application.blockers.includes("submission_history_submission_unverified");
}

export function manualContinuationMessage(application: Application, hasEmployerUrl: boolean): string {
  if (!hasEmployerUrl) return "An employer application link is not available yet. Automatic verification must locate it before manual continuation is available.";
  if (!canContinueManually(application)) return "Employer submission requires completed verification, required answers and your approval. You can review the prepared CV while those checks continue.";
  return "Use Start approved manual application to continue with the exact reviewed materials.";
}
