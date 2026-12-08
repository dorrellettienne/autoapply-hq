import assert from "node:assert/strict";
import test from "node:test";
import { employerAllowed, postingFilter, readProjection, syncState } from "../lib/hq-read";
import { browserRead, commandsDisabled, serviceUpdate, type StoredProjection } from "../lib/hq-server";
import { syntheticProjection } from "./fixture";

const now = Date.parse("2026-12-02T12:00:00.000Z");
const origin = "http://127.0.0.1";
const owner = { "oai-authenticated-user-id": "fixture-owner" };
const service = { "x-autoapply-agent-authorization": "Bearer fixture-service" };


test("employer identity gate matches the adapter on protected aliases and ambiguous identities", () => {
  for (const name of [
    "NCC Group", "NCC Group plc", "NCC Group UK", "NCC", "nccgroup.com",
    "N.C.C. Group", "ＮＣＣ＿Ｇｒｏｕｐ", "N\u200bCC Group", "Example / NCC Group",
    "Confidential client", "", null, "unknown", "Example or Other", 123,
  ]) assert.equal(employerAllowed(name), false);
  assert.equal(employerAllowed("Société Exemple (UK)"), true);
});

test("only the authenticated owner can read, and responses strip fields outside the contract", async () => {
  const source = syntheticProjection(now);
  const stored = { payload: JSON.stringify({ ...source, candidate_email: "private@synthetic.test",
    applications: [{ ...source.applications[0], raw_answer: "private", command_result: "private" }, ...source.applications.slice(1)],
  }), updatedAt: source.generated_at };
  const forbidden = () => { throw new Error("Unauthorised caller accessed D1"); };
  for (const [headers, expected] of [[{}, 401], [service, 401], [{ "oai-authenticated-user-id": "other" }, 403]] as const) {
    const response = await browserRead(new Request(origin, { headers }), "fixture-owner", forbidden);
    assert.equal(response.status, expected);
    assert.equal(response.headers.get("cache-control"), "private, no-store");
  }
  assert.equal((await browserRead(new Request(origin, {headers: owner}), undefined, forbidden)).status, 403);
  const success = await browserRead(new Request(origin, { headers: owner }), "fixture-owner", async () => stored);
  assert.equal(success.status, 200);
  assert.equal(success.headers.get("cache-control"), "private, no-store");
  const payload = await success.json() as { projection: unknown };
  assert.deepEqual(payload.projection, source);
});

test("service ingress rejects direct commands, corrupt references and protected records without storage", async () => {
  const data = syntheticProjection(now);
  const send = (body: unknown, headers: HeadersInit = service) => new Request(origin, {
    method: "POST", headers, body: JSON.stringify(body),
  });
  const fail = async () => assert.fail("Invalid request reached D1");
  const callers: HeadersInit[] = [{}, owner, { ...owner, ...service }, { "x-autoapply-agent-authorization": "fixture-service" }];
  for (const headers of callers) {
    assert.equal((await serviceUpdate(send({ kind: "read_projection", projection: data }, headers), "fixture-service", fail, now)).status, 401);
  }
  assert.equal(commandsDisabled().status, 405);
  for (const kind of ["exchange", "result", "prepare", "approve", "inspect", "policy"]) {
    assert.equal((await serviceUpdate(send({ kind }), "fixture-service", fail, now)).status, 405);
  }
  for (const employer of ["NCC Group plc", "N.C.C. Group", "Unknown", null]) {
    const projection = { ...data, vacancies: [{ ...data.vacancies[0], employer }, ...data.vacancies.slice(1)] };
    assert.equal((await serviceUpdate(send({ kind: "read_projection", projection }), "fixture-service", fail, now)).status, 400);
  }
  const dangling = { ...data, vacancies: data.vacancies.slice(1) };
  assert.equal((await serviceUpdate(send({ kind: "read_projection", projection: dangling }), "fixture-service", fail, now)).status, 400);
  const run = await serviceUpdate(send({ kind: "read_projection", projection: { ...data, raw: "private" } }),
    "fixture-service", async (validated) => {
      assert.deepEqual(validated, data);
      return true;
    }, now);
  assert.deepEqual(await run.json(), { status: "accepted" });
});

test("stored corruption and empty state use generic responses", async () => {
  const read = (row?: StoredProjection) => browserRead(new Request(origin, {headers: owner}), "fixture-owner", async () => row);
  assert.deepEqual(await (await read()).json(), { projection: null, received_at: null, commands: [] });
  const response = await read({ payload: JSON.stringify({ version: 1, applications: [{ raw: "private" }] }),
    updatedAt: new Date(now).toISOString() });
  assert.equal(response.status, 503);
  assert.doesNotMatch(await response.text(), /private/);
});

test("rolling age, unknown dates and stale or offline synchronisation", () => {
  const data = readProjection.parse(syntheticProjection(now));
  assert.deepEqual(data.vacancies.slice(0, 3).map((row) => postingFilter(row, now)), ["fresh", "older", "unknown"]);
  assert.equal(postingFilter(data.vacancies[0], now + 22 * 3_600_000), "older");
  assert.equal(syncState(data.generated_at, data.generated_at, now), "current");
  assert.equal(syncState(data.generated_at, data.generated_at, now + 91_000), "stale");
  assert.equal(syncState(data.generated_at, data.generated_at, now + 301_000), "offline");
});

test("read projection accepts long evidence-linked CV claims without changing their text", () => {
  const source = syntheticProjection(now);
  const claim = "e".repeat(548);
  const projection = {
    ...source,
    applications: [{ ...source.applications[0], cv: { ...source.applications[0].cv!, evidence_linked_claims: [claim] },
    }, ...source.applications.slice(1)],
  };
  assert.deepEqual(readProjection.parse(projection).applications[0].cv?.evidence_linked_claims, [claim]);
});


test("receipt application state updates only scoped rows and cannot roll back newer state",async () => {
  const {mergeApplicationStates}=await import("../lib/hq-read");
  const original=syntheticProjection(now);
  const app=original.applications[0], vacancy=original.vacancies.find(v=>v.id===app.vacancy_id)!;
  const state={generated_at:new Date(now+1000).toISOString(),application:{...app,questions:[]},vacancy};
  const receipt={id:"fixture",status:"completed",result:{application_state:state}};
  const merged=mergeApplicationStates(original,[receipt]);
  assert.equal(merged.applications[0].acknowledged_command_id,"fixture");
  assert.equal(merged.generated_at,original.generated_at);
  assert.deepEqual(merged.policy,original.policy);
  assert.equal(original.applications[0].acknowledged_command_id,undefined);
  const newer={...receipt,id:"newer",result:{application_state:{...state,generated_at:new Date(now+2000).toISOString()}}};
  const latest=mergeApplicationStates(merged,[newer]);
  assert.equal(mergeApplicationStates(latest,[receipt]).applications[0].acknowledged_command_id,"newer");
  const wrong={...receipt,result:{application_state:{...state,application:{...state.application,id:999}}}};
  assert.equal(mergeApplicationStates(original,[wrong]).applications[0].acknowledged_command_id,undefined);
});


test("known employer link survives projection independently of current verification", () => {
  const data = syntheticProjection(now);
  const app = data.applications[0];
  const parsed = readProjection.parse({...data, applications: [{...app, employer_url: "https://example.org/careers/123", review_ready: false}, ...data.applications.slice(1)]});
  assert.equal(parsed.applications[0].employer_url, "https://example.org/careers/123");
  assert.equal(parsed.applications[0].review_ready, false);
});
