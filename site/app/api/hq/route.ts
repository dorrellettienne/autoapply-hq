import { env } from "cloudflare:workers";
import { desc, eq, inArray } from "drizzle-orm";
import { getDb } from "@/db";
import { commands, snapshots } from "@/db/schema";
import { browserRead, commandsDisabled } from "@/lib/hq-server";

import { requestedCommandIds } from "@/lib/command-state";

export const dynamic = "force-dynamic";

export function GET(request: Request) {
  const db = getDb();
  return browserRead(request, env.HQ_OWNER_USER_ID, async () => {
    const [row] = await db.select().from(snapshots).where(eq(snapshots.id, "phase1"));
    return row;
  }, async () => {
    const rows = await db.select({ id: commands.id, action: commands.action, applicationId: commands.applicationId,
      status: commands.status, updatedAt: commands.updatedAt, result: commands.result })
      .from(commands).orderBy(desc(commands.createdAt)).limit(30);
    const ids = requestedCommandIds(request.url);
    const requested = ids.length ? await db.select({ id: commands.id, action: commands.action, applicationId: commands.applicationId,
      status: commands.status, updatedAt: commands.updatedAt, result: commands.result })
      .from(commands).where(inArray(commands.id, ids)) : [];
    // Active requests must not disappear when newer commands fill the history window.
    return [...new Map([...rows, ...requested].map(row => [row.id, row])).values()].map((row) => {
      let result: Record<string, unknown> | null = null;
      try { result = row.result ? JSON.parse(row.result) as Record<string, unknown> : null; } catch { result = null; }
      return { id: row.id, action: row.action, application_id: row.applicationId,
        status: row.status, updated_at: row.updatedAt, result };
    });
  }, async () => {
    const [snapshot] = await db.select({at:snapshots.updatedAt}).from(snapshots).where(eq(snapshots.id,"phase1"));
    const [command] = await db.select({at:commands.updatedAt}).from(commands).orderBy(desc(commands.updatedAt)).limit(1);
    return (snapshot?.at ?? "") + "/" + (command?.at ?? "");
  });
}

export const POST = commandsDisabled;
export const PUT = commandsDisabled;
export const PATCH = commandsDisabled;
export const DELETE = commandsDisabled;
