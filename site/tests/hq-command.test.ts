import assert from "node:assert/strict";
import test from "node:test";
import { browserCommand, browserRead, serviceCommandUpdate, serviceUpdate } from "../lib/hq-server";
import { syntheticProjection } from "./fixture";

const now = Date.parse("2026-12-02T12:00:00.000Z");
const origin = "https://autoapply.example.invalid";
const owner = { "oai-authenticated-user-id": "fixture-owner", origin, "sec-fetch-site": "same-origin" };
const service = { "x-autoapply-agent-authorization": "Bearer fixture-service" };
const projection = syntheticProjection(now);
const stored = { payload: JSON.stringify(projection), updatedAt: new Date(now).toISOString() };
const command = (patch: Record<string, unknown> = {}) => ({
  id: "a9a81a0a-a7f4-4d7e-a601-5c6718dbed01", action: "priority", application_id: 1,
  payload: { value: 10 }, expected_generated_at: projection.generated_at, ...patch,
});

test("applied correction uses the owner-only scoped command queue", async () => {
  let inserts = 0;
  const queue = { load: async () => stored, insert: async () => {
    inserts++; return { duplicate: false, status: "pending" };
  } };
  const body = command({ action: "local_action", payload: { values: {
    action: "correct_not_applied", token: "a".repeat(64),
    reason: "Synthetic mistaken Applied record", confirmed: "yes",
  } } });
  const post = (headers = owner) => browserCommand(new Request(origin + "/api/hq/command", {
    method: "POST", headers: { ...headers, "content-type": "application/json" },
    body: JSON.stringify(body),
  }), "fixture-owner", queue, now);
  assert.equal((await post({ ...owner, "oai-authenticated-user-id": "other" })).status, 403);
  assert.equal(inserts, 0);
  assert.equal((await post()).status, 202);
  assert.equal(inserts, 1);
});

test("owner can queue an employer recheck but cannot assert form verification", async () => {
  let inserts = 0;
  const queue = {
    load: async () => stored,
    insert: async () => { inserts++; return { duplicate: false, status: "pending" }; },
  };
  const post = (action: string) => browserCommand(new Request(origin + "/api/hq/command", {
    method: "POST", headers: { ...owner, "content-type": "application/json" },
    body: JSON.stringify(command({ action: "local_action", payload: {
      values: { action, token: "current-token" },
    } })),
  }), "fixture-owner", queue, now);
  assert.equal((await post("recheck_employer")).status, 202);
  assert.equal((await post("mark_form_verified")).status, 400);
  assert.equal(inserts, 1);
});

test("service authentication requires the dedicated agent header and rejects legacy or visitor credentials", async () => {
  let operations = 0;
  const save = async () => { operations++; return true; };
  const queue = { save, take: async () => { operations++; return []; }, settle: async () => true };
  const variants = [
    { body: { kind: "poll" }, send: (request: Request, secret: string | undefined) => serviceCommandUpdate(request, secret, queue, now) },
    { body: { kind: "read_projection", projection }, send: (request: Request, secret: string | undefined) => serviceUpdate(request, secret, save, now) },
  ];
  const rejected: Record<string, string>[] = [
    {},
    { authorization: "Bearer fixture-service" },
    { "x-autoapply-agent-authorization": "fixture-service" },
    { "x-autoapply-agent-authorization": "Basic fixture-service" },
    { "x-autoapply-agent-authorization": "Bearer wrong-service" },
    { "x-autoapply-agent-authorization": "Bearer fixture-service extra" },
    { "x-autoapply-agent-authorization": "Bearer wrong-service", authorization: "Bearer fixture-service" },
    { ...service, "oai-authenticated-user-id": "fixture-owner" },
  ];
  for (const variant of variants) {
    const request = (headers: Record<string, string>) => new Request(origin + "/api/agent", {
      method: "POST", headers, body: JSON.stringify(variant.body),
    });
    for (const headers of rejected) {
      assert.equal((await variant.send(request(headers), "fixture-service")).status, 401);
    }
    assert.equal((await variant.send(request(service), undefined)).status, 401);
    assert.equal(operations, 0);
  }
  for (const variant of variants) {
    const request = new Request(origin + "/api/agent", {
      method: "POST", headers: service, body: JSON.stringify(variant.body),
    });
    assert.equal((await variant.send(request, "fixture-service")).status, 200);
  }
  assert.equal(operations, variants.length);
});

test("owner, same-origin, typed scope, freshness and duplicate command guards", async () => {
  let inserts = 0;
  const queue = {
    load: async () => stored,
    insert: async () => { inserts++; return { duplicate: inserts > 1, status: "pending" }; },
  };
  const post = (body: unknown, headers: Record<string, string> = owner, stamp = now) => browserCommand(
    new Request(origin + "/api/hq/command", { method: "POST", headers: { ...headers, "content-type": "application/json" }, body: JSON.stringify(body) }),
    "fixture-owner", queue, stamp,
  );
  assert.equal((await post(command(), { origin })).status, 401);
  assert.equal((await post(command(), { ...owner, origin: "https://attacker.example" })).status, 403);
  assert.equal((await post(command(), { ...owner, "sec-fetch-site": "cross-site" })).status, 403);
  assert.equal((await post(command(), { ...owner, "oai-authenticated-user-id": "another-owner" })).status, 403);
  const unsupported = await post(command({ action: "execute" }));
  assert.equal(unsupported.status, 400);
  const stale = await post(command(), owner, now + 121_000);
  assert.equal(stale.status, 409);
  const outOfScope = await post(command({ application_id: 999 }));
  assert.equal(outOfScope.status, 404);
  const accepted = await post(command());
  assert.equal(accepted.status, 202);
  const duplicate = await post(command());
  assert.equal(duplicate.status, 200);
  assert.equal(inserts, 2);
  const protectedProjection = { ...projection, vacancies: projection.vacancies.map((row, index) => index ? row : { ...row, employer: "NCC Group" }) };
  const badQueue = { load: async () => ({ ...stored, payload: JSON.stringify(protectedProjection) }), insert: async () => assert.fail("Protected command reached D1") };
  const protectedPost = await browserCommand(new Request(origin + "/api/hq/command", { method: "POST",
    headers: { ...owner, "content-type": "application/json" }, body: JSON.stringify(command()) }), "fixture-owner", badQueue, now);
  assert.equal(protectedPost.status, 503);
});

test("service command transport is separately authenticated and returns bounded pending commands", async () => {
  let saved = false;
  let settled: unknown;
  const item = { id: "a9a81a0a-a7f4-4d7e-a601-5c6718dbed01", action: "priority", application_id: 1,
    payload: { value: 10 }, expected_generated_at: projection.generated_at };
  const queue = { save: async () => { saved = true; return true; }, take: async (limit: number) => { assert.equal(limit, 5); return [item]; },
    settle: async (...args: unknown[]) => { settled = args; return true; } };
  const post = (body: unknown, headers: Record<string, string> = service) => serviceCommandUpdate(new Request(origin + "/api/agent", {
    method: "POST", headers: { ...headers, "content-type": "application/json" }, body: JSON.stringify(body),
  }), "fixture-service", queue, now);
  assert.equal((await post({ kind: "exchange", projection }, {})).status, 401);
  assert.equal((await post({ kind: "exchange", projection }, { ...service, "oai-authenticated-user-id": "fixture-owner" })).status, 401);
  const exchange = await post({ kind: "exchange", projection });
  assert.equal(exchange.status, 200);
  assert.equal(saved, true);
  assert.deepEqual((await exchange.json() as { commands: unknown[] }).commands, [item]);
  assert.equal((await post({ kind: "result", id: item.id, status: "completed", result: { summary: "Priority saved" } })).status, 200);
  assert.equal((await post({ kind: "result", id: item.id, status: "completed", result: { raw_answer: "private" } })).status, 400);
  assert.ok(settled);
});

test("private document ingress authenticates service and rejects changed bytes", async () => {
  const bytes = new TextEncoder().encode("%PDF-1.4\nfixture-only\n");
  const sha256 = Buffer.from(await crypto.subtle.digest("SHA-256", bytes)).toString("hex");
  let writes = 0;
  const queue = { save: async () => true, take: async () => [], settle: async () => true,
    saveDocument: async (key: string) => { assert.equal(key, `cv-1-1-${sha256}`); writes++; } };
  const body = {kind:"document", application_id:1, version:1, sha256, base64:Buffer.from(bytes).toString("base64")};
  const post = (value: unknown, headers: Record<string,string> = service) => serviceCommandUpdate(new Request(origin + "/api/agent", {method:"POST",headers,body:JSON.stringify(value)}), "fixture-service", queue, now);
  assert.equal((await post(body, {})).status,401);
  assert.equal((await post({...body,sha256:"0".repeat(64)})).status,400);
  assert.equal(writes,0);
  assert.equal((await post(body)).status,200);
  assert.equal(writes,1);
});


test("lightweight pickup requires service authentication and never writes a full projection", async () => {
  const queue = {save:async () => assert.fail("Poll wrote a projection"),take:async (limit:number) => { assert.equal(limit,5); return []; },settle:async () => true};
  const request = (headers:Record<string,string>,body:unknown={kind:"poll"}) => new Request(origin+"/api/agent",{
    method:"POST",headers:{"content-type":"application/json",...headers},body:JSON.stringify(body)});
  assert.equal((await serviceCommandUpdate(request({}),"fixture-service",queue,now)).status,401);
  assert.equal((await serviceCommandUpdate(request({...service,...owner}),"fixture-service",queue,now)).status,401);
  assert.equal((await serviceCommandUpdate(request(service,{kind:"poll",command:"execute"}),"fixture-service",queue,now)).status,400);
  const result=await serviceCommandUpdate(request(service),"fixture-service",queue,now);
  assert.equal(result.status,200);
  assert.deepEqual(await result.json(),{status:"accepted",commands:[]});
});

test("owner command-status polling skips the large snapshot read",async () => {
  const request=new Request(origin+"/api/hq?commands_only=1",{headers:owner});
  const result=await browserRead(request,"fixture-owner",async () => assert.fail("Loaded full snapshot"),async () => []);
  assert.equal(result.status,200);
  assert.deepEqual(await result.json(),{commands_only:true,commands:[]});
});


test("a full sync does not reject a fresh token-fenced answer, while stale answers stay rejected",async () => {
  const updated={...projection,generated_at:new Date(now+1000).toISOString()};
  const queue={load:async()=>({payload:JSON.stringify(updated),updatedAt:new Date(now+1000).toISOString()}),
    insert:async()=>({duplicate:false,status:"pending"})};
  const post=(body:unknown)=>browserCommand(new Request(origin+"/api/hq/command",{
    method:"POST",headers:{...owner,"content-type":"application/json"},body:JSON.stringify(body)}),"fixture-owner",queue,now+1000);
  const answer=command({action:"local_action",application_id:1,payload:{values:{action:"answer",
    token:"a".repeat(64),field:"browser-fixture",value:"fixture answer"}}});
  assert.equal((await post(answer)).status,202);
  assert.equal((await post(command())).status,409);
  assert.equal((await post({...answer,expected_generated_at:new Date(now-121000).toISOString()})).status,409);
  assert.equal((await post({...answer,payload:{values:{action:"answer",token:"invalid"}}})).status,409);
});


test("unchanged owner snapshots return 304 without loading payloads",async () => {
  const request=new Request(origin+"/api/hq",{headers:{...owner,"if-none-match":JSON.stringify("snapshot/receipt")}});
  const result=await browserRead(request,"fixture-owner",async()=>assert.fail("Unchanged payload loaded"),
    async()=>assert.fail("Unchanged receipts loaded"),async()=>"snapshot/receipt");
  assert.equal(result.status,304);
  const denied=await browserRead(new Request(origin+"/api/hq",{headers:{"if-none-match":JSON.stringify("snapshot/receipt")}}),
    "fixture-owner",async()=>assert.fail("Anonymous read"),async()=>[],async()=>"snapshot/receipt");
  assert.equal(denied.status,401);
});


test("lost acknowledgements recover the exact request after snapshot expiry without another write", async () => {
  let inserts = 0;
  let saved: ReturnType<typeof import("../lib/hq-server").parseCommand> = null;
  const queue = {
    load: async () => stored,
    lookup: async (item: NonNullable<typeof saved>) => saved ? {
      status: JSON.stringify(saved) === JSON.stringify(item) ? "completed" : "conflict",
    } : undefined,
    insert: async (item: NonNullable<typeof saved>) => { saved = item; inserts++; return { duplicate: false, status: "pending" }; },
  };
  const post = (body: unknown, stamp: number, headers = owner) => browserCommand(new Request(origin + "/api/hq/command", {
    method: "POST", headers: { ...headers, "content-type": "application/json" }, body: JSON.stringify(body),
  }), "fixture-owner", queue, stamp);
  const original = command({action: "history", payload: {status: "submission_unverified", reference: "Synthetic manual submission"}});
  assert.equal((await post(original, now)).status, 202);
  const recovered = await post(original, now + 600_000);
  assert.equal(recovered.status, 200);
  assert.deepEqual(await recovered.json(), { status: "completed", duplicate: true });
  assert.equal(inserts, 1);
  assert.equal((await post({...original, payload: {status: "previously_submitted", reference: "Different outcome"}}, now + 600_000)).status, 409);
  assert.equal((await post(original, now + 600_000, {...owner, "oai-authenticated-user-id": "other"})).status, 403);
  assert.equal((await post({...original, id: "b9a81a0a-a7f4-4d7e-a601-5c6718dbed01"}, now + 600_000)).status, 409);
  assert.equal(inserts, 1);
});
