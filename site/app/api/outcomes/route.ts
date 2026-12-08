import { env } from "cloudflare:workers";
import { and, desc, eq } from "drizzle-orm";
import { z } from "zod";
import { getDb } from "@/db";
import { outcomes, snapshots } from "@/db/schema";
import { json, owner, sameOrigin } from "@/lib/hq-server";
import { readProjection } from "@/lib/hq-read";

export const dynamic = "force-dynamic";

const outcomeTypes = ["acknowledged", "assessment", "interview", "offer", "hired", "rejected", "withdrawn", "other"] as const;
const inputShape = z.object({
  application_id: z.number().int().positive().safe(),
  outcome: z.enum(outcomeTypes),
  outcome_date: z.string().date(),
  notes: z.string().max(1500).default(""),
}).strict();

async function ensureTable() {
  const binding = env.DB;
  if (!binding) throw new Error("D1 binding DB is unavailable.");
  await binding.prepare(`CREATE TABLE IF NOT EXISTS hq_outcomes (
    id TEXT PRIMARY KEY NOT NULL,
    application_id INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    outcome_date TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
  )`).run();
  await binding.prepare("CREATE INDEX IF NOT EXISTS hq_outcomes_application_date ON hq_outcomes(application_id, outcome_date)").run();
}

async function appliedApplication(applicationId: number) {
  const db = getDb();
  const [snapshot] = await db.select({ payload: snapshots.payload }).from(snapshots).where(eq(snapshots.id, "phase1"));
  if (!snapshot) return false;
  const parsed = readProjection.safeParse(JSON.parse(snapshot.payload));
  if (!parsed.success) return false;
  const application = parsed.data.applications.find(row => row.id === applicationId);
  return Boolean(application && (application.submission === "confirmed" || application.history.status === "previously_submitted"));
}

export async function GET(request: Request) {
  const status = owner(request, env.HQ_OWNER_USER_ID);
  if (status !== 200) return json({ error: "Owner sign-in is required." }, status);
  const applicationId = Number(new URL(request.url).searchParams.get("application_id"));
  if (!Number.isSafeInteger(applicationId) || applicationId < 1) return json({ error: "A valid application is required." }, 400);
  try {
    if (!await appliedApplication(applicationId)) return json({ error: "This application is not in Applied." }, 404);
    await ensureTable();
    const db = getDb();
    const rows = await db.select().from(outcomes).where(eq(outcomes.applicationId, applicationId))
      .orderBy(desc(outcomes.outcomeDate), desc(outcomes.createdAt)).limit(100);
    return json({ outcomes: rows });
  } catch (error) {
    console.error("GET /api/outcomes failed", error instanceof Error ? error.message : "Unknown error");
    return json({ error: "Outcomes could not be loaded." }, 503);
  }
}

export async function POST(request: Request) {
  const status = owner(request, env.HQ_OWNER_USER_ID);
  if (status !== 200) return json({ error: "Owner sign-in is required." }, status);
  if (!sameOrigin(request)) return json({ error: "A same-origin request is required." }, 403);
  if (request.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/json") return json({ error: "JSON request required." }, 415);
  let raw: unknown;
  try { raw = await request.json(); } catch { return json({ error: "Invalid request." }, 400); }
  const parsed = inputShape.safeParse(raw);
  if (!parsed.success) return json({ error: "Check the outcome, date and notes." }, 400);
  try {
    if (!await appliedApplication(parsed.data.application_id)) return json({ error: "This application is not in Applied." }, 404);
    await ensureTable();
    const db = getDb();
    const record = { id: crypto.randomUUID(), applicationId: parsed.data.application_id, outcome: parsed.data.outcome,
      outcomeDate: parsed.data.outcome_date, notes: parsed.data.notes.trim(), createdAt: new Date().toISOString() };
    await db.insert(outcomes).values(record);
    return json({ outcome: record }, 201);
  } catch (error) {
    console.error("POST /api/outcomes failed", error instanceof Error ? error.message : "Unknown error");
    return json({ error: "The outcome could not be saved." }, 503);
  }
}

export async function DELETE(request: Request) {
  const status = owner(request, env.HQ_OWNER_USER_ID);
  if (status !== 200) return json({ error: "Owner sign-in is required." }, status);
  if (!sameOrigin(request)) return json({ error: "A same-origin request is required." }, 403);
  const query = new URL(request.url).searchParams;
  const applicationId = Number(query.get("application_id"));
  const id = query.get("id") ?? "";
  if (!Number.isSafeInteger(applicationId) || applicationId < 1 || !/^[0-9a-f-]{36}$/i.test(id)) return json({ error: "A valid outcome is required." }, 400);
  try {
    if (!await appliedApplication(applicationId)) return json({ error: "This application is not in Applied." }, 404);
    await ensureTable();
    await getDb().delete(outcomes).where(and(eq(outcomes.id, id), eq(outcomes.applicationId, applicationId)));
    return json({ deleted: true });
  } catch (error) {
    console.error("DELETE /api/outcomes failed", error instanceof Error ? error.message : "Unknown error");
    return json({ error: "The outcome could not be removed." }, 503);
  }
}
