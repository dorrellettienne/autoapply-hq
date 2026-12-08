import { env } from "cloudflare:workers";
import { eq, sql } from "drizzle-orm";
import { getDb } from "@/db";
import { commands, snapshots } from "@/db/schema";
import { commandsDisabled, parseCommand, serviceCommandUpdate } from "@/lib/hq-server";

export const dynamic = "force-dynamic";

export function POST(request: Request) {
  const db = getDb();
  return serviceCommandUpdate(request, env.HQ_AGENT_SECRET, {
    saveDocument: async (key, payload) => {
      await db.insert(snapshots).values({id: key, payload, updatedAt: new Date().toISOString()}).onConflictDoNothing();
    },
    save: async (data, updatedAt) => {
      const payload = JSON.stringify(data);
      const rows = await db.insert(snapshots).values({ id: "phase1", payload, updatedAt })
        .onConflictDoUpdate({ target: snapshots.id, set: { payload, updatedAt },
          setWhere: sql`json_extract(${snapshots.payload}, '$.generated_at') < ${data.generated_at}` })
        .returning({ id: snapshots.id });
      return rows.length === 1;
    },
    take: async (limit) => {
      const cutoff = new Date(Date.now() - 5 * 60_000).toISOString();
      await db.update(commands).set({ status: "failed", payload: "{}", result: JSON.stringify({ summary: "Command expired before backend processing; refresh and resubmit." }), updatedAt: new Date().toISOString() })
        .where(sql`${commands.status} = 'pending' AND ${commands.createdAt} < ${cutoff}`);
      const rows = await db.select().from(commands).where(eq(commands.status, "pending"))
        .orderBy(commands.createdAt).limit(limit);
      return rows.flatMap((row) => {
        try {
          const saved = JSON.parse(row.payload) as Record<string, unknown>;
          const expected = saved._expected_generated_at;
          delete saved._expected_generated_at;
          const command = parseCommand({ id: row.id, action: row.action, application_id: row.applicationId,
            payload: saved, expected_generated_at: expected });
          return command ? [{ id: command.id, action: command.action, application_id: command.applicationId,
            payload: command.payload, expected_generated_at: command.expectedGeneratedAt }] : [];
        } catch { return []; }
      });
    },
    settle: async (id, status, result, updatedAt) => {
      if (result.application_state) {
        const state = result.application_state as {application:{id:number};vacancy:{source_id:string}};
        const [command] = await db.select().from(commands).where(eq(commands.id,id)).limit(1);
        if (!command || command.applicationId !== state.application.id) return false;
      }
      const encoded = JSON.stringify(result);
      const changed = await db.update(commands).set({ status, result: encoded, payload: "{}", updatedAt })
        .where(sql`${commands.id} = ${id} AND ${commands.status} = 'pending'`).returning({ id: commands.id });
      if (changed.length) return true;
      const [existing] = await db.select().from(commands).where(eq(commands.id, id)).limit(1);
      return existing?.status === status && existing.result === encoded;
    },
  });
}

export const GET = commandsDisabled;
export const PUT = commandsDisabled;
export const PATCH = commandsDisabled;
export const DELETE = commandsDisabled;
