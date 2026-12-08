import type { Projection } from "./hq-read";

export type CommandReceipt = { id: string; status: string; updated_at: string };

// A terminal receipt and its published state are different acknowledgements.
export function commandSettled(receipt: CommandReceipt | undefined, projection: Projection | null | undefined): boolean {
  if (!receipt) return false;
  if (["rejected", "failed"].includes(receipt.status)) return true;
  return receipt.status === "completed" && Boolean(projection && (
    projection.applications.some(app => app.acknowledged_command_id === receipt.id)
    || Date.parse(projection.generated_at) > Date.parse(receipt.updated_at)
  ));
}

// Even commands without per-application readback need a full snapshot to settle.
export function commandsOnlyPoll(hasSnapshot: boolean, hasPending: boolean, lastFullRead: number, now: number): boolean {
  return hasSnapshot && hasPending && now - lastFullRead < 5_000;
}

export function commandPollUrl(commandsOnly: boolean, ids: Iterable<string>): string {
  const query = new URLSearchParams();
  if (commandsOnly) query.set("commands_only", "1");
  const pending = [...new Set(ids)];
  if (pending.length) query.set("command_ids", pending.join(","));
  return "/api/hq" + (query.size ? "?" + query.toString() : "");
}

export function requestedCommandIds(url: string): string[] {
  const raw = new URL(url).searchParams.get("command_ids");
  if (!raw) return [];
  const ids = [...new Set(raw.split(","))];
  if (ids.length > 100 || ids.some(id => !/^[0-9a-f-]{36}$/i.test(id))) return [];
  return ids;
}
