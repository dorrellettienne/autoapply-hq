import { z } from "zod";

const words = new Set([
  "anonymous", "agency", "client", "confidential", "confidential company",
  "employer", "hidden", "n a", "na", "none", "null", "private", "redacted",
  "stealth", "tbc", "tbd", "undisclosed", "unknown", "unverified",
]);

export function employerAllowed(value: unknown): value is string {
  if (typeof value !== "string" || !value.trim() || /[/|?]|\s(?:or|on behalf of)\s/i.test(value)) return false;
  const normalized = value.normalize("NFKD").toLowerCase();
  if (/[\p{Cc}\p{Cf}]/u.test(normalized)) return false;
  const key = normalized.replace(/\p{M}/gu, "").match(/[\p{L}\p{N}]+/gu)?.join(" ");
  if (!key || !/\p{L}/u.test(key) || words.has(key)) return false;
  const compact = key.replaceAll(" ", "");
  return !key.split(" ").includes("ncc")
    && !compact.startsWith("ncc")
    && !compact.includes("nccgroup")
    && !/confidential|undisclosed|unknown|redacted|unverified|anonymous|\b(?:stealth|recruitment agency|private client|not disclosed)\b/.test(key);
}

const text = z.string().min(1).max(512);
const list = z.array(text).max(100);
const code = z.string().regex(/^[a-z][a-z0-9_]{0,79}$/);
const codes = z.array(code).max(100);
const id = z.number().int().positive().safe();
const score = z.number().min(0).max(100);
const instant = z.string().datetime({ offset: true });
const day = z.string().date();

export const stages = [
  "awaiting_preparation", "processing", "needs_candidate_input", "system_blocked",
  "ready_for_review", "approved", "submission_uncertain", "confirmed_submission", "closed",
] as const;

const vacancy = z.object({
  id, source_id: text, employer: text.refine(employerAllowed), title: text.nullable(),
  posted_at: z.union([instant, day]).nullable(),
  posting_bucket: z.enum(["fresh", "recent", "older", "unknown"]),
  location: text.nullable(),
  arrangement: z.enum(["remote", "hybrid", "onsite"]).nullable(),
  salary: z.object({
    minimum: z.number().nonnegative().nullable(), maximum: z.number().nonnegative().nullable(),
    currency: text.nullable(), frequency: text.nullable(),
  }),
  listing_url: z.string().nullish(),
  verified_destination: z.string().nullish(),
  description_gzip: z.string().nullish(),
  essential: z.array(z.string()).optional(),
  desirable: z.array(z.string()).optional(),
  experience: z.array(z.string()).optional(),
  minimum_years: z.number().nullish(),
  requirements_summary: z.string().nullish(),
  qualification_requirements: list,
  availability: z.enum(["open", "closed", "unknown"]),
  verification: z.object({ status: z.enum(["employer_form", "requisition", "unverified"]), at: instant.nullable() }),
  suitability: z.object({
    score: score.nullable(),
    status: z.enum(["confirmed", "provisional", "unavailable"]),
    source: z.enum(["manual", "publisher"]).nullable(),
    reason: z.enum(["current", "missing", "stale", "conflicting", "undated"]),
    gaps: list,
  }),
});

const application = z.object({
  id, vacancy_id: id,
  selected: z.boolean().optional(),
  acknowledged_command_id: z.string().optional(),
  application_state_at: z.string().datetime({ precision: 3 }).optional(),
  candidate_action_blocked: z.boolean().optional(),
  verification_progress: z.object({phase:z.string(),message:z.string(),next_attempt_at:z.string().nullable()}).optional(),
  blocked_actions: z.array(z.string()).optional(),
  workflow_group: z.enum(["preparing","review","applied","closed"]).optional(),
  review_group: z.enum(["Needs your answer","Approved and awaiting submission","Ready for review"]).nullable().optional(),
  employer_url: z.string().url().nullable().optional(),
  pending_attempts: z.array(z.string()).optional(),
  local_controls: z.object({ token: z.string().min(1).max(256), policy: z.string().nullable().optional() }).optional(),
  progress: z.object({ stage: z.number(), total: z.number(), label: z.string(), registered: z.boolean(), ready: z.boolean() }).nullable().optional(),
  fields: z.array(z.object({ id: z.string(), label: z.string(), type: z.string(), choices: z.array(z.string()).optional(), can_remember: z.boolean().optional(), requirement: z.string().optional(), required: z.boolean().nullable().optional() }).passthrough()).optional(),
  review_snapshot: z.object({ fingerprint: z.string(), manual: z.boolean(), employer_url: z.string().url().regex(/^https:\/\//).optional() }).nullable().optional(),
  stage: z.enum(stages),
  priority: z.number().int().min(-100).max(100).nullable(),
  preparation: code.nullable(),
  policy_allows: z.boolean(),
  eligibility: z.enum(["attention", "no_reported_issues"]),
  blockers: codes, questions: list,
  review_ready: z.boolean(),
  cv: z.object({
    pdf_filename: z.string().max(512).optional(),
    pdf_sha256: z.string().regex(/^[a-f0-9]{64}$/).nullable().optional(),
    pdf_base64: z.string().max(2700000).nullable().optional(),
    text: z.string().max(100000).optional(),
    version: id, quality: code, warnings: codes, blockers: codes,
    document_url: z.string().regex(/^https:\/\/docs\.google\.com\/document\/d\/[A-Za-z0-9_-]+\/edit$/).nullable(),
    ats: z.object({
      provider: z.enum(["ats_resume_checker", "hybrid_ats"]), at: instant.nullable(),
      initial_structure: score, final_structure: score, initial_keywords: score, final_keywords: score,
    }).nullable(),
    evidence_linked_claims: z.array(z.string().min(1).max(1024)).max(100),
  }).nullable(),
  approval: z.enum(["current", "needs_recheck", "none"]),
  submission: z.enum(["confirmed", "uncertain", "none"]),
  history: z.object({
    status: code,
    outcomes: z.array(z.enum(["acknowledged", "assessment", "interview", "rejected", "withdrawn"])).max(5),
    events: z.array(z.object({ action: code, at: instant })).max(10),
  }),
});

export const applicationState = z.object({
  generated_at: z.string().datetime({ precision: 3 }),
  application,
  vacancy,
}).strict().refine(state => state.application.vacancy_id === state.vacancy.id);

export type ApplicationState = z.infer<typeof applicationState>;

export const readProjection = z.object({
  version: z.literal(2),
  generated_at: z.string().datetime({ precision: 3 }),
  vacancies: z.array(vacancy).max(10_000),
  applications: z.array(application).max(10_000),
  preferences: z.object({
    salary_floor_gbp: z.number().int().nonnegative(),
    locations: list, arrangements: list, qualifications: list,
  }),
  policy: z.object({
    status: z.enum(["active", "inactive", "expired", "scope_unverified"]),
    expires_at: instant.nullable(), application_ids: z.array(id).max(10_000),
  }),
  health: z.object({
    discovery_status: z.enum(["complete", "partial", "failed", "unavailable"]),
    discovery_last_attempt: instant.nullable(),
    discovery_last_success: instant.nullable(),
    worker_status: z.enum(["active_request", "unverified"]),
  }),
}).superRefine((data, context) => {
  const vacancyIds = new Set(data.vacancies.map((row) => row.id));
  const apps = new Map(data.applications.map((row) => [row.id, row]));
  const inPolicy = new Set(data.policy.application_ids);
  const invalid = (
    vacancyIds.size !== data.vacancies.length
    || apps.size !== data.applications.length
    || inPolicy.size !== data.policy.application_ids.length
    || data.policy.status !== "active" && inPolicy.size > 0
    || [...inPolicy].some((key) => !apps.has(key))
    || data.applications.some((row) => !vacancyIds.has(row.vacancy_id) || row.policy_allows !== inPolicy.has(row.id))
  );
  if (invalid) context.addIssue({ code: "custom", message: "Invalid projection references." });
});

export type Projection = z.infer<typeof readProjection>;
export type Vacancy = z.infer<typeof vacancy>;
export type Application = z.infer<typeof application>;

export function syncState(generatedAt: string, receivedAt: string, now = Date.now()) {
  const elapsed = now - Date.parse(receivedAt);
  const sourceAge = now - Date.parse(generatedAt);
  if (!Number.isFinite(elapsed) || !Number.isFinite(sourceAge) || elapsed > 300_000) return "offline";
  return elapsed > 90_000 || sourceAge > 90_000 ? "stale" : "current";
}

export function postingFilter(row: Vacancy, now = Date.now()): "fresh" | "older" | "unknown" {
  if (!row.posted_at || row.posting_bucket === "unknown") return "unknown";
  if (row.posted_at.length === 10) return "older";
  const age = now - Date.parse(row.posted_at);
  if (!Number.isFinite(age) || age < 0) return "unknown";
  return age <= 86_400_000 ? "fresh" : "older";
}


// Receipt state is authoritative backend readback. It updates only matching
// scoped rows and never advances the full snapshot's freshness or policy.
export function mergeApplicationStates(projection: Projection, receipts: Array<Record<string, unknown>>): Projection {
  const data = {...projection, applications:[...projection.applications],vacancies:[...projection.vacancies]};
  const states = receipts.filter(r => r.status === "completed" || r.status === "rejected").flatMap(r => {
    const parsed = applicationState.safeParse((r.result as Record<string, unknown> | null)?.application_state);
    return parsed.success && Date.parse(parsed.data.generated_at) > Date.parse(data.generated_at)
      ? [{state:parsed.data,id:String(r.id)}] : [];
  }).sort((a,b) => a.state.generated_at.localeCompare(b.state.generated_at));
  for (const {state,id} of states) {
    const index = data.applications.findIndex(a => a.id === state.application.id && a.vacancy_id === state.vacancy.id);
    const vacancyIndex = data.vacancies.findIndex(v => v.id === state.vacancy.id && v.source_id === state.vacancy.source_id);
    if (index < 0 || vacancyIndex < 0 ||
      Date.parse(state.generated_at) <= Date.parse(data.applications[index].application_state_at ?? data.generated_at)) continue;
    data.applications[index] = {...state.application,acknowledged_command_id:id,application_state_at:state.generated_at};
    data.vacancies[vacancyIndex] = state.vacancy;
  }
  return data;
}
