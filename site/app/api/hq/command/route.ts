import { env } from "cloudflare:workers";
import { eq } from "drizzle-orm";
import { getDb } from "@/db";
import { commands, snapshots } from "@/db/schema";
import { browserCommand, json } from "@/lib/hq-server";

export const dynamic = "force-dynamic";

export function POST(request: Request) {
  const db = getDb();
  return browserCommand(request, env.HQ_OWNER_USER_ID, {
    lookup: async command => {
      const [existing] = await db.select().from(commands).where(eq(commands.id, command.id)).limit(1);
      if (!existing) return undefined;
      const payload = JSON.stringify({ ...command.payload, _expected_generated_at: command.expectedGeneratedAt });
      return { status: existing.action === command.action && existing.applicationId === command.applicationId
        && existing.payload === payload ? existing.status : "conflict" };
    },
    load: async () => {
      const [row] = await db.select().from(snapshots).where(eq(snapshots.id, "phase1"));
      return row;
    },
    insert: async (command, createdAt) => {
      const payload = JSON.stringify({ ...command.payload, _expected_generated_at: command.expectedGeneratedAt });
      const [existing] = await db.select().from(commands).where(eq(commands.id, command.id)).limit(1);
      if (existing) {
        return existing.action === command.action && existing.applicationId === command.applicationId
          && existing.payload === payload
          ? { duplicate: true, status: existing.status } : { duplicate: true, status: "conflict" };
      }
      const inserted = await db.insert(commands).values({ id: command.id, action: command.action,
        applicationId: command.applicationId, payload, status: "pending", createdAt,
        updatedAt: createdAt, result: null }).onConflictDoNothing().returning({ id: commands.id });
      if (!inserted.length) {
        const [current] = await db.select().from(commands).where(eq(commands.id, command.id)).limit(1);
        return current && current.action === command.action && current.applicationId === command.applicationId
          && current.payload === payload
          ? { duplicate: true, status: current.status } : { duplicate: true, status: "conflict" };
      }
      return { duplicate: false, status: "pending" };
    },
  });
}

export const GET = () => json({ error: "Use the owner workspace endpoint." }, 405);
export const PUT = GET;
export const PATCH = GET;
export const DELETE = GET;
