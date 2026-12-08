import assert from "node:assert/strict";
import test from "node:test";
import { commandSettled, commandsOnlyPoll, commandPollUrl, requestedCommandIds } from "../lib/command-state";
import { syntheticProjection } from "./fixture";

test("every command settles from receipt readback or a newer full projection", () => {
  const now = Date.now();
  const projection = syntheticProjection(now);
  const receipt = { id: "command", status: "completed", updated_at: new Date(now + 1000).toISOString() };
  assert.equal(commandSettled(receipt, projection), false);
  assert.equal(commandSettled(receipt, { ...projection, generated_at: receipt.updated_at }), false);
  assert.equal(commandSettled(receipt, { ...projection, generated_at: new Date(now + 2000).toISOString() }), true);
  const readback = { ...projection, applications: [{ ...projection.applications[0], acknowledged_command_id: receipt.id }] };
  assert.equal(commandSettled(receipt, readback), true);
  assert.equal(commandSettled({ ...receipt, status: "pending" }, readback), false);
  for (const status of ["rejected", "failed"]) assert.equal(commandSettled({ ...receipt, status }, null), true);
  assert.equal(commandSettled(undefined, projection), false);
});

test("pending commands cannot starve full-state polling when readback is absent", () => {
  const now = Date.now();
  const old = syntheticProjection(now);
  const receipt = { id: "global-preferences", status: "completed", updated_at: new Date(now + 1000).toISOString() };
  assert.equal(commandSettled(receipt, old), false);
  assert.equal(commandsOnlyPoll(true, true, now, now + 4999), true);
  assert.equal(commandsOnlyPoll(true, true, now, now + 5000), false);
  assert.equal(commandSettled(receipt, syntheticProjection(now + 5000)), true);
  assert.equal(commandsOnlyPoll(true, false, now, now + 100), false);
  assert.equal(commandsOnlyPoll(false, true, now, now + 100), false);
});


test("active command identities are requested independently of recent history", () => {
  const ids = ["a9a81a0a-a7f4-4d7e-a601-5c6718dbed01", "b9a81a0a-a7f4-4d7e-a601-5c6718dbed01"];
  for (const commandsOnly of [true, false]) {
    const url = new URL(commandPollUrl(commandsOnly, [...ids, ids[0]]), "https://example.test");
    assert.deepEqual(requestedCommandIds(url.href), ids);
    assert.equal(url.searchParams.has("commands_only"), commandsOnly);
  }
  assert.deepEqual(requestedCommandIds("https://example.test/api/hq?command_ids=invalid"), []);
  assert.equal(commandPollUrl(false, []), "/api/hq");
});
