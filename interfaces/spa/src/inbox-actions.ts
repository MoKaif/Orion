import type { InboxItem } from "./api";

/** A 200 response is not proof that an approval was applied. */
export async function readJSONResponse<T>(response: Response): Promise<T> {
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || data.ok === false || data.error) {
    const message = data?.reason || data?.error || data?.detail || data?.message;
    throw new Error(typeof message === "string" ? message :
      data ? `Request failed (${response.status})` : "The server did not confirm the action. Refresh and try again.");
  }
  return data as T;
}

const ROUTES: Record<string, (id: number) => string> = {
  curator: id => `/plugins/curator/proposals/${id}`,
  curator_question: id => `/plugins/curator/questions/${id}`,
  curator_memory: id => `/plugins/curator/memory-prompts/${id}`,
  herald: id => `/plugins/herald/outbox/${id}`,
  maintainer: id => `/plugins/maintainer/tasks/${id}`,
  treasurer: id => `/plugins/finance/insights/${id}`,
  chronos: id => `/plugins/chronos/proposals/${id}`,
  model_scout: id => `/plugins/model_scout/recommendations/${id}`,
};

export function inboxDecision(item: InboxItem, action: string) {
  if (!Number.isSafeInteger(item.id) || item.id < 1) throw new Error("Invalid inbox item ID");
  // The legacy World Model card URL returns HTML and expects form data. Its JSON API is /reviews.
  if (item.origin === "world_model") return { url: `/reviews/${item.id}`, body: { action } };
  const expected = ROUTES[item.origin]?.(item.id);
  const url = item.action_url || expected;
  if (!url || !new RegExp(`^/plugins/[a-z][a-z0-9_-]*/[a-z][a-z0-9_/-]*/${item.id}$`).test(url)
      || (expected && url !== expected)) {
    throw new Error("This inbox source has no valid decision handler. Refresh the inbox before trying again.");
  }
  if (item.origin === "curator_question" || item.origin === "curator_memory") {
    return { url, body: { answer: action } };
  }
  const translated = item.origin === "curator" && action === "accept" ? "apply"
    : item.origin === "herald" && action === "accept" ? "send"
    : item.origin === "herald" && action === "reject" ? "cancel" : action;
  return { url, body: { action: translated } };
}

export async function resolveInboxAction(item: InboxItem, action: string,
  request: typeof fetch = fetch): Promise<unknown> {
  const decision = inboxDecision(item, action);
  const response = await request(decision.url, { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(decision.body) });
  return readJSONResponse(response);
}
