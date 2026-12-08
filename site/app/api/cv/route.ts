import { env } from "cloudflare:workers";
import { eq } from "drizzle-orm";
import { getDb } from "@/db";
import { snapshots } from "@/db/schema";
import { owner, json } from "@/lib/hq-server";
import { readProjection } from "@/lib/hq-read";
export async function GET(request: Request) {
  const status = owner(request, env.HQ_OWNER_USER_ID);
  if (status !== 200) return json({error: "Owner access required."}, status);
  const params = new URL(request.url).searchParams;
  const id = Number(params.get("id")), version = Number(params.get("version"));
  if (!Number.isSafeInteger(id) || !Number.isSafeInteger(version) || id < 1 || version < 1) return json({error:"Invalid document."},400);
  const db = getDb();
  const [snapshot] = await db.select().from(snapshots).where(eq(snapshots.id,"phase1"));
  try {
    const data = readProjection.parse(JSON.parse(snapshot.payload));
    const app = data.applications.find(a => a.id === id && a.cv?.version === version);
    const hash = app?.cv?.pdf_sha256;
    if (!hash) return json({error:"Current registered PDF unavailable."},404);
    const [doc] = await db.select().from(snapshots).where(eq(snapshots.id,`cv-${id}-${version}-${hash}`));
    if (!doc) return json({error:"PDF synchronisation pending."},503);
    const value = JSON.parse(doc.payload);
    const bytes = Uint8Array.from(atob(value.base64), c => c.charCodeAt(0));
    const filename = app?.cv?.pdf_filename || `Application-${id}-CV-v${version}.pdf`;
    return new Response(bytes, {headers:{"Content-Type":"application/pdf","Content-Disposition":`attachment; filename="application.pdf"; filename*=UTF-8''${encodeURIComponent(filename)}`,"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}});
  } catch {return json({error:"Document unavailable."},503);}
}
