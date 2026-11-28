import assert from "node:assert/strict";
import { test } from "node:test";
import { inboxDecision, resolveInboxAction } from "../src/inbox-actions.ts";
import type { InboxItem } from "../src/api.ts";

function item(origin: string, path?: string): InboxItem {
  return { origin, id: 3, created_at: "", prov_agent: "Fixture", prov_label: "Fixture", action_url: path };
}

test("each source sends its actual decision to its own endpoint, even when IDs collide", () => {
  const cases = [
    ["world_model", "accept", "/reviews/3", { action: "accept" }],
    ["curator", "apply", "/plugins/curator/proposals/3", { action: "apply" }],
    ["curator", "accept", "/plugins/curator/proposals/3", { action: "apply" }],
    ["curator_question", "yes", "/plugins/curator/questions/3", { answer: "yes" }],
    ["curator_memory", "  My exact words\n", "/plugins/curator/memory-prompts/3", { answer: "  My exact words\n" }],
    ["herald", "accept", "/plugins/herald/outbox/3", { action: "send" }],
    ["herald", "reject", "/plugins/herald/outbox/3", { action: "cancel" }],
    ["maintainer", "reject", "/plugins/maintainer/tasks/3", { action: "reject" }],
    ["treasurer", "remember", "/plugins/finance/insights/3", { action: "remember" }],
    ["chronos", "accept", "/plugins/chronos/proposals/3", { action: "accept" }],
    ["model_scout", "accept", "/plugins/model_scout/recommendations/3", { action: "accept" }],
  ] as const;
  for (const [origin, action, url, body] of cases) assert.deepEqual(inboxDecision(item(origin), action), { url, body });
  assert.equal(inboxDecision(item("world_model", "/ui/reviews/3"), "accept").url, "/reviews/3");
});

test("new plugins can declare a handler; unknown sources never fall through to World Model", () => {
  assert.equal(inboxDecision(item("new_plugin", "/plugins/new_plugin/proposals/3"), "accept").url,
    "/plugins/new_plugin/proposals/3");
  assert.throws(() => inboxDecision(item("new_plugin"), "accept"), /handler/);
  for (const path of ["https://example.invalid/3", "//example.invalid/3", "/reviews/3",
    "/plugins/model_scout/recommendations/99", "/plugins/model_scout/../reviews/3"]) {
    assert.throws(() => inboxDecision(item("model_scout", path), "accept"), /handler/);
  }
});

test("a successful HTTP response with ok:false is surfaced, not treated as acceptance", async () => {
  const fakeFetch = (async () => Response.json({ ok: false, reason: "Cannot write the backup" })) as typeof fetch;
  await assert.rejects(resolveInboxAction(item("curator"), "apply", fakeFetch), /Cannot write the backup/);
});

test("World Model errors and HTTP approval errors retain their useful explanations", async () => {
  const notFound = (async () => Response.json({ error: "review not found" })) as typeof fetch;
  const paused = (async () => Response.json({ detail: "Execution is paused" }, { status: 409 })) as typeof fetch;
  await assert.rejects(resolveInboxAction(item("world_model"), "accept", notFound), /review not found/);
  await assert.rejects(resolveInboxAction(item("maintainer"), "approve", paused), /Execution is paused/);
});

test("HTML responses cannot masquerade as saved decisions", async () => {
  const fakeFetch = (async () => new Response("<html>not an API</html>")) as typeof fetch;
  await assert.rejects(resolveInboxAction(item("world_model"), "accept", fakeFetch), /did not confirm/);
});

test("successful decisions POST JSON and return the server's confirmed result", async () => {
  const calls: [string, RequestInit | undefined][] = [];
  const fakeFetch = (async (url: string, init?: RequestInit) => {
    calls.push([url, init]);
    return Response.json({ ok: true, outcome: "trial_approved" });
  }) as typeof fetch;
  assert.deepEqual(await resolveInboxAction(item("model_scout"), "accept", fakeFetch),
    { ok: true, outcome: "trial_approved" });
  assert.equal(calls[0][0], "/plugins/model_scout/recommendations/3");
  assert.equal(calls[0][1]?.method, "POST");
  assert.deepEqual(JSON.parse(String(calls[0][1]?.body)), { action: "accept" });
});
