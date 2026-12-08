import type { Application, Projection, Vacancy } from "../lib/hq-read";

export function syntheticProjection(now = Date.now()): Projection {
  const time = (hours = 0) => new Date(now - hours * 3_600_000).toISOString();
  const role = (id: number, title: string, employer: string): Vacancy => ({
    id, source_id: "synthetic-" + id, employer, title,
    posted_at: id === 3 ? null : time(id === 2 ? 36 : 3),
    posting_bucket: id === 3 ? "unknown" : id === 2 ? "recent" : "fresh",
    location: "Manchester, UK", arrangement: "hybrid",
    salary: { minimum: 33_000, maximum: 41_000, currency: "GBP", frequency: "year" },
    qualification_requirements: ["Relevant qualification or equivalent experience"], availability: "open",
    verification: { status: "employer_form", at: time(2) },
    suitability: { score: id === 2 ? 69 : 84, status: id === 2 ? "provisional" : "confirmed",
      source: id === 2 ? null : "publisher", reason: id === 2 ? "stale" : "current", gaps: ["Service monitoring"] },
  });

  const app = (id: number, stage: Application["stage"]): Application => ({
    id, vacancy_id: id, stage, priority: 0, preparation: null, policy_allows: id === 1,
    eligibility: "no_reported_issues", blockers: [], questions: [],
    review_ready: stage === "ready_for_review", cv: null, approval: "none",
    submission: "none", history: { status: "no_matching_record", events: [], outcomes: [] },
  });

  return {
    version: 2, generated_at: time(),
    vacancies: [
      role(1, "Software Support Engineer", "Tern Labs (synthetic)"),
      role(2, "Junior Platform Developer", "Juniper Tools (synthetic)"),
      role(3, "Systems Support Analyst", "Marsh Works (synthetic)"),
      role(4, "Application Engineer", "Harbour Studio (synthetic)"),
    ],
    applications: [
      { ...app(1, "ready_for_review"), preparation: "completed",
        cv: { version: 2, quality: "passed_with_warnings", warnings: ["ats_recommendations"], blockers: [],
          document_url: null, ats: { provider: "hybrid_ats", at: time(1),
            initial_structure: 75, final_structure: 91, initial_keywords: 61, final_keywords: 84 },
          evidence_linked_claims: ["Improved the test coverage of a reporting workflow."] } },
      { ...app(2, "needs_candidate_input"), questions: ["Can you attend the office twice a week?"] },
      { ...app(3, "system_blocked"), blockers: ["materials_quality_not_current"], preparation: "review_required" },
      { ...app(4, "confirmed_submission"), submission: "confirmed",
        history: { status: "confirmed_previous_application", events: [], outcomes: ["acknowledged"] } },
    ],
    preferences: { salary_floor_gbp: 29_000, locations: ["Manchester"], arrangements: ["hybrid", "remote"], qualifications: [] },
    policy: { status: "active", expires_at: time(-24), application_ids: [1] },
    health: { discovery_status: "complete", discovery_last_attempt: time(1), discovery_last_success: time(1), worker_status: "unverified" },
  };
}
