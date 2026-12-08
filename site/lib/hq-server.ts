import { applicationState, mergeApplicationStates, readProjection, type Projection } from "./hq-read";
import { z } from "zod";

export type StoredProjection = { payload: string; updatedAt: string };
type Reader = () => Promise<StoredProjection | undefined>;
type Writer = (data: Projection, receivedAt: string) => Promise<boolean>;

const commandPayloads = {
  local_action: z.object({ values: z.record(z.string(), z.string().max(2000)).refine(value => ["employer_link", "recheck_employer", "location", "answer", "not_applied", "already_applied", "prepare", "revoke", "interest", "approve", "execute", "confirm_receipt", "correct_not_applied"].includes(value.action)) }).strict(),
  interested: z.object({ source_id: z.string().min(1).max(256) }).strict(),
  decline: z.object({ expected_state: z.string().min(1).max(64), source_id: z.string().min(1).max(256) }).strict(),
  priority: z.object({ value: z.number().int().min(-100).max(100) }).strict(),
  history: z.object({ status: z.enum(["clear", "previously_submitted", "submission_unverified"]), reference: z.string().min(1).max(500) }).strict(),
  screening: z.object({ question_id: z.string().min(1).max(100), value: z.string().min(1).max(2000), source: z.string().min(1).max(300), scope: z.enum(["application", "recurring"]), category: z.enum(["work_authorisation", "sponsorship", "notice_period", "salary", "location", "remote_preferences", "technical_experience", "declaration", "other"]) }).strict(),
  prepare: z.object({}).strict(),
  review: z.object({}).strict(),
  quality: z.object({}).strict(),
  approve: z.object({ fingerprint: z.string().regex(/^[a-f0-9]{64}$/), materials_version: z.number().int().positive(), manual: z.literal(true) }).strict(),
  revoke: z.object({}).strict(),
  preferences: z.object({ salary_floor_gbp: z.number().int().min(0).max(1_000_000).optional(), locations: z.array(z.string().min(1).max(100)).max(20).optional(), arrangements: z.array(z.enum(["remote", "hybrid", "onsite"])).max(3).optional() }).strict().refine((value) => Object.keys(value).length > 0),
} as const;

export type SiteCommandAction = keyof typeof commandPayloads;
export type SiteCommand = { id: string; action: SiteCommandAction; applicationId: number; payload: Record<string, unknown>; expectedGeneratedAt: string };

export function sameOrigin(request: Request) {
  const origin = request.headers.get("origin");
  const fetchSite = request.headers.get("sec-fetch-site");
  try {
    return origin === new URL(request.url).origin && (fetchSite === null || fetchSite === "same-origin");
  } catch {
    return false;
  }
}

export function parseCommand(value: unknown): SiteCommand | null {
  if (!value || typeof value !== "object") return null;
  const row = value as Record<string, unknown>;
  if (typeof row.id !== "string" || !/^[0-9a-f-]{36}$/i.test(row.id)
    || typeof row.action !== "string" || !Object.hasOwn(commandPayloads, row.action)
    || typeof row.application_id !== "number" || !Number.isSafeInteger(row.application_id)
    || row.application_id < 0 || typeof row.expected_generated_at !== "string"
    || !row.payload || typeof row.payload !== "object" || Array.isArray(row.payload)) return null;
  const action = row.action as SiteCommandAction;
  const payload = commandPayloads[action].safeParse(row.payload);
  if (!payload.success) return null;
  return { id: row.id, action, applicationId: row.application_id, payload: payload.data, expectedGeneratedAt: row.expected_generated_at };
}

const browserCommandShape = z.object({
  id: z.string().regex(/^[0-9a-f-]{36}$/i), action: z.string(), application_id: z.number().int().safe().nonnegative(),
  payload: z.record(z.string(), z.unknown()), expected_generated_at: z.string().datetime({ precision: 3 }),
}).strict();

type CommandQueue = {
  load: Reader;
  lookup?: (command: SiteCommand) => Promise<{ status: string } | undefined>;
  insert: (command: SiteCommand, createdAt: string) => Promise<{ duplicate: boolean; status: string }>;
};

export async function browserCommand(request: Request, expectedOwner: string | undefined, queue: CommandQueue, now = Date.now()) {
  const status = owner(request, expectedOwner);
  if (status !== 200) return json({ error: "Owner sign-in is required." }, status);
  if (!sameOrigin(request)) return json({ error: "A same-origin request is required." }, 403);
  if (request.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/json") {
    return json({ error: "JSON request required." }, 415);
  }
  let raw: unknown;
  try { raw = await boundedJson(request); } catch (error) {
    return error instanceof RangeError ? json({ error: "Request too large." }, 413) : json({ error: "Invalid request." }, 400);
  }
  const requestShape = browserCommandShape.safeParse(raw);
  const command = parseCommand(raw);
  if (!requestShape.success || !command) return json({ error: "Unsupported or invalid command." }, 400);
  try {
    // Rechecking the same request is read-only, including after snapshot expiry.
    const existing = await queue.lookup?.(command);
    if (existing) return existing.status === "conflict"
      ? json({ error: "This request ID was already used for a different command." }, 409)
      : json({ status: existing.status, duplicate: true });
    const row = await queue.load();
    if (!row) return json({ error: "The latest backend update is unavailable." }, 503);
    const parsed = readProjection.safeParse(JSON.parse(row.payload));
    if (!parsed.success) return json({ error: "The saved update could not be verified." }, 503);
    const generated = Date.parse(parsed.data.generated_at);
    const values = command.payload.values as Record<string, unknown> | undefined;
    const answerWithExactToken = command.action === "local_action" && values?.action === "answer"
      && typeof values.token === "string" && /^[a-f0-9]{64}$/.test(values.token);
    const expected = Date.parse(command.expectedGeneratedAt);
    // Answer writes are fenced again by the exact application token in Python.
    // An unrelated full sync must not reject an otherwise current answer.
    if (command.expectedGeneratedAt !== parsed.data.generated_at && !answerWithExactToken
      || now - expected > 120_000 || expected > now + 30_000 || now - generated > 120_000
      || now - Date.parse(row.updatedAt) > 120_000 || generated > now + 30_000) {
      return json({ error: "This view is stale. Refresh before making a change." }, 409);
    }
    const application = command.applicationId > 0 ? parsed.data.applications.find((app) => app.id === command.applicationId) : undefined;
    if (command.applicationId > 0 && !application) {
      return json({ error: "Application is outside the current workspace scope." }, 404);
    }
    if (command.action === "interested" || command.action === "decline") {
      const sourceId = command.payload.source_id;
      if (typeof sourceId !== "string" || !parsed.data.vacancies.some((row) => row.source_id === sourceId)) {
        return json({ error: "Vacancy is outside the current workspace scope." }, 404);
      }
      if (application && parsed.data.vacancies.find((row) => row.id === application.vacancy_id)?.source_id !== sourceId) {
        return json({ error: "Vacancy does not match the application." }, 409);
      }
    } else if (command.action !== "preferences" && command.applicationId < 1) {
      return json({ error: "This command requires an application." }, 400);
    }
    const stored = await queue.insert(command, new Date(now).toISOString());
    if (stored.status === "conflict") return json({ error: "This request ID was already used for a different command." }, 409);
    return json({ status: stored.duplicate ? stored.status : "pending", duplicate: stored.duplicate }, stored.duplicate ? 200 : 202);
  } catch {
    return json({ error: "The command could not be queued." }, 503);
  }
}

type ServiceQueue = {
  saveDocument?: (key: string, payload: string) => Promise<void>;
  save: Writer;
  take: (limit: number) => Promise<unknown[]>;
  settle: (id: string, status: "completed" | "rejected" | "failed", result: Record<string, unknown>, updatedAt: string) => Promise<boolean>;
};

const resultSchema = z.object({
  summary: z.string().max(300).optional(),
  application_state: applicationState.optional(),
  fingerprint: z.string().regex(/^[a-f0-9]{64}$/).optional(),
  materials_version: z.number().int().positive().safe().optional(),
  request_id: z.string().regex(/^[a-f0-9]{64}$/).optional(),
  invalidated: z.boolean().optional(),
}).strict();

export async function serviceCommandUpdate(request: Request, secret: string | undefined, queue: ServiceQueue, now = Date.now()) {
  if (!await serviceAuthorized(request, secret)) return json({ error: "Service authentication is required." }, 401);
  if (Number(request.headers.get("content-length")) > MAX_BYTES) return json({ error: "Update too large." }, 413);
  let body: unknown;
  try { body = await boundedJson(request); } catch (error) {
    return error instanceof RangeError ? json({ error: "Update too large." }, 413) : json({ error: "Invalid update." }, 400);
  }
  if (!body || typeof body !== "object" || !("kind" in body)) return json({ error: "Invalid update." }, 400);
  try {
    if (body.kind === "poll") {
      if (!z.object({kind: z.literal("poll")}).strict().safeParse(body).success) return json({error:"Invalid command poll."},400);
      return json({status:"accepted",commands:await queue.take(5)});
    }
    if (body.kind === "document") {
      const doc = z.object({ kind: z.literal("document"), application_id: z.number().int().positive(), version: z.number().int().positive(), sha256: z.string().regex(/^[a-f0-9]{64}$/), base64: z.string().max(1800000) }).strict().safeParse(body);
      if (!doc.success || !queue.saveDocument) return json({error: "Invalid document."}, 400);
      const bytes = Uint8Array.from(atob(doc.data.base64), c => c.charCodeAt(0));
      const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), b => b.toString(16).padStart(2, "0")).join("");
      if (digest !== doc.data.sha256 || new TextDecoder().decode(bytes.slice(0,5)) !== "%PDF-") return json({error: "Document verification failed."}, 400);
      await queue.saveDocument(`cv-${doc.data.application_id}-${doc.data.version}-${digest}`, JSON.stringify(doc.data));
      return json({status: "accepted"});
    }
    if (body.kind === "read_projection" || body.kind === "exchange") {
      if (!("projection" in body)) return json({ error: "Invalid update." }, 400);
      const parsed = readProjection.safeParse(body.projection);
      if (!parsed.success || Date.parse(parsed.data.generated_at) > now + 30_000) return json({ error: "Invalid read projection." }, 400);
      if (new TextEncoder().encode(JSON.stringify(parsed.data)).byteLength > MAX_BYTES) return json({ error: "Update too large." }, 413);
      const accepted = await queue.save(parsed.data, new Date(now).toISOString());
      if (body.kind === "read_projection") return json({ status: accepted ? "accepted" : "unchanged" });
      const commands = await queue.take(5);
      return json({ status: accepted ? "accepted" : "unchanged", commands });
    }
    if (body.kind === "result" && "id" in body && "status" in body && "result" in body) {
      if (typeof body.id !== "string" || !/^[0-9a-f-]{36}$/i.test(body.id)
        || !["completed", "rejected", "failed"].includes(String(body.status))) return json({ error: "Invalid command receipt." }, 400);
      const result = resultSchema.safeParse(body.result);
      if (!result.success || result.data.application_state &&
        Date.parse(result.data.application_state.generated_at) > now + 30_000) return json({ error: "Invalid command receipt." }, 400);
      const accepted = await queue.settle(body.id, body.status as "completed" | "rejected" | "failed", result.data, new Date(now).toISOString());
      return accepted ? json({ status: "accepted" }) : json({ error: "Command receipt is stale or unknown." }, 409);
    }
    return commandsDisabled();
  } catch {
    return json({ error: "The update could not be stored." }, 503);
  }
}

export function json(data: unknown, status = 200) {
  return Response.json(data, {
    status,
    headers: {
      "Cache-Control": "private, no-store",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
    },
  });
}

export function owner(request: Request, expected: string | undefined) {
  const visitor = request.headers.get("oai-authenticated-user-id");
  if (!visitor) return 401;
  return expected && visitor === expected ? 200 : 403;
}

// Temporary bootstrap: the owner-private Sites gateway and the verified owner
// email must both agree before revealing the Site-specific ID to that owner.
// Once an ID is configured this route is permanently disabled until removed.
async function serviceAuthorized(request: Request, expected: string | undefined) {
  // Sites owns the standard Authorization header; keep the independent agent
  // credential in its dedicated header without accepting the legacy transport.
  const credential = request.headers.get("x-autoapply-agent-authorization")?.match(/^Bearer (\S+)$/)?.[1];
  if (!expected || !credential || request.headers.has("oai-authenticated-user-id")) return false;
  const digest = async (value: string) => new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
  const [a, b] = await Promise.all([digest(credential), digest(expected)]);
  return a.reduce((difference, value, index) => difference | (value ^ b[index]), 0) === 0;
}

export function commandsDisabled() {
  return json({ error: "This workspace is read-only." }, 405);
}

export async function browserRead(request: Request, expectedOwner: string | undefined, load: Reader, loadCommands: () => Promise<Array<Record<string, unknown>>> = async () => [], loadVersion?: () => Promise<string>) {
  const status = owner(request, expectedOwner);
  if (status !== 200) return json({ error: "Owner sign-in is required." }, status);
  try {
    if (new URL(request.url).searchParams.get("commands_only") === "1") {
      return json({commands_only:true,commands:await loadCommands()});
    }
    const etag = loadVersion ? JSON.stringify(await loadVersion()) : null;
    if (etag && request.headers.get("if-none-match") === etag) {
      return new Response(null,{status:304,headers:{"ETag":etag,"Cache-Control":"private, no-store","Vary":"Cookie"}});
    }
    const row = await load();
    if (!row) return json({ projection: null, received_at: null, commands: await loadCommands() });
    const result = readProjection.safeParse(JSON.parse(row.payload));
    if (!result.success) return json({ error: "The saved update could not be verified." }, 503);
    const receipts = await loadCommands();
    const response = json({ projection: mergeApplicationStates(result.data,receipts), received_at: row.updatedAt, commands: receipts });
    if (etag) response.headers.set("ETag",etag);
    return response;
  } catch {
    return json({ error: "The saved update is unavailable." }, 503);
  }
}

// Leave headroom below D1's 2,000,000-byte row limit.
const MAX_BYTES = 1_900_000;

async function boundedJson(request: Request) {
  const reader = request.body?.getReader();
  if (!reader) throw new SyntaxError();
  let size = 0;
  let body = "";
  const decoder = new TextDecoder("utf-8", { fatal: true });
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BYTES) {
        await reader.cancel();
        throw new RangeError();
      }
      body += decoder.decode(value, { stream: true });
    }
    return JSON.parse(body + decoder.decode()) as unknown;
  } finally {
    reader.releaseLock();
  }
}

export async function serviceUpdate(request: Request, secret: string | undefined, save: Writer, now = Date.now()) {
  if (!await serviceAuthorized(request, secret)) return json({ error: "Service authentication is required." }, 401);
  if (Number(request.headers.get("content-length")) > MAX_BYTES) return json({ error: "Update too large." }, 413);
  let body: unknown;
  try {
    body = await boundedJson(request);
  } catch (error) {
    return error instanceof RangeError ? json({ error: "Update too large." }, 413) : json({ error: "Invalid update." }, 400);
  }
  if (!body || typeof body !== "object" || !("kind" in body) || body.kind !== "read_projection" || !("projection" in body)) {
    return commandsDisabled();
  }
  const result = readProjection.safeParse(body.projection);
  if (!result.success || Date.parse(result.data.generated_at) > now + 30_000) {
    return json({ error: "Invalid read projection." }, 400);
  }
  if (new TextEncoder().encode(JSON.stringify(result.data)).byteLength > MAX_BYTES) {
    return json({ error: "Update too large." }, 413);
  }
  try {
    const accepted = await save(result.data, new Date(now).toISOString());
    return json({ status: accepted ? "accepted" : "unchanged" });
  } catch {
    return json({ error: "The update could not be stored." }, 503);
  }
}
