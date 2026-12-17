import assert from "node:assert/strict";
import { test } from "node:test";

import { APIConnectionError, ConflictError, InvalidRequestError, MemoryLayer, NotFoundError, RateLimitError } from "../src/index.ts";
import { memoryLayerTools } from "../src/ai.ts";

const MEMORY = {
  id: "m1", user_id: "asha", text: "Asha lives in Pune.", confidence: 0.9, status: "active",
  trust: "user", created_at: "2026-11-30T00:00:00Z",
};
const SEARCH = {
  hits: [{ rank: 1, memory: MEMORY, breakdown: { cosine: 0.8, recency: 1, confidence: 0.9, graph: 0, keyword: 1, entity: 0, score: 0.7 } }],
  turns: [], weights: {}, include_history: false, ranked: true,
};

function fake(...responses: (Response | Error)[]) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next!;
  }) as unknown as typeof fetch;
  return { calls, fetchImpl, body: (i = -1) => JSON.parse(calls.at(i)!.init.body as string) };
}
const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json" } });

test("add sends one user turn and the key", async () => {
  const f = fake(json({ changes: [], facts_extracted: 0, facts_dropped: 0 }));
  const client = new MemoryLayer({ apiKey: "mr_a_b", baseUrl: "https://mem.test/", fetch: f.fetchImpl });
  await client.add("I moved to Pune.", { userId: "asha" });
  assert.equal(f.calls[0]!.url, "https://mem.test/memories/add");
  assert.equal((f.calls[0]!.init.headers as Record<string, string>).authorization, "Bearer mr_a_b");
  assert.deepEqual(f.body(), { user_id: "asha", messages: [{ role: "user", content: "I moved to Pune." }] });
});

test("search maps options to the API's names", async () => {
  const f = fake(json(SEARCH));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  const result = await client.search("where", { userId: "asha", k: 3, turnsK: 2, asOf: new Date("2026-01-01T00:00:00Z"), trust: ["user"] });
  assert.deepEqual(f.body(), { user_id: "asha", k: 3, trust: ["user"], as_of: "2026-01-01T00:00:00.000Z", query: "where", turns_k: 2 });
  assert.equal(result.hits[0]!.breakdown!.keyword, 1);
});

test("errors carry status and detail", async () => {
  const f = fake(json({ detail: "memory not found" }, 404));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await assert.rejects(client.explain("nope"), (error: unknown) => {
    assert.ok(error instanceof NotFoundError);
    assert.equal(error.status, 404);
    assert.equal(error.detail, "memory not found");
    return true;
  });
});

test("connection failures are retried, then raised", async () => {
  const f = fake(new TypeError("fetch failed"), json({ status: "ok", version: "x", graph_enabled: false }));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  assert.equal((await client.health()).status, "ok");
  const g = fake(new TypeError("down"), new TypeError("down"));
  await assert.rejects(new MemoryLayer({ baseUrl: "http://x", fetch: g.fetchImpl, maxRetries: 1 }).health(), APIConnectionError);
  assert.equal(g.calls.length, 2);
});

test("update can clear expiry with null; ids are escaped", async () => {
  const f = fake(json(MEMORY));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.update("a/b", { expiresAt: null });
  assert.equal(f.calls[0]!.url, "https://mem.test/memories/a%2Fb");
  assert.deepEqual(f.body(), { expires_at: null });
});

test("turns reads the conversation with its memories", async () => {
  const conversation = {
    user_id: "acme:42", truncated: true, withheld: 2,
    turns: [{
      id: "t1", user_id: "acme:42", agent_id: null, session_id: null, message_id: "m1", role: "user",
      content: "My card is [payment card ending 1111].", said_at: null, created_at: "2026-12-08T10:00:00Z",
      source: "user", sensitivity: ["payment_card"],
      memories: [{ id: "m9", status: "active", kind: "fact", text: "x" }],
    }],
  };
  const f = fake(json(conversation));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  const result = await client.turns("acme:42", { limit: 50 });
  assert.equal(f.calls[0]!.url, "https://mem.test/scopes/acme%3A42/turns?limit=50");
  assert.equal(f.calls[0]!.init.method, "GET");
  assert.equal(result.turns[0]!.memories[0]!.kind, "fact");
  assert.equal(result.withheld, 2);
});

test("revert and verify with a receipt", async () => {
  const f = fake(json({ reverted: [] }), json({ ok: true }));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.revert("asha", { sourceMessageIds: ["evil-1"] }, "incident 7", { dryRun: true });
  assert.deepEqual(f.body(0), { source_message_ids: ["evil-1"], reason: "incident 7", dry_run: true });
  await client.verifyAudit({ audit_seq: 7, chain_head: "ab" });
  assert.equal(f.calls[1]!.url, "https://mem.test/audit/verify?anchor_seq=7&anchor_hash=ab");
});

test("AI SDK tools search and remember for one user", async () => {
  const f = fake(json(SEARCH), json({ changes: [{ relation: "NEW", status: "active" }], facts_extracted: 1, facts_dropped: 0 }));
  const tools = memoryLayerTools({ client: new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl }), userId: "asha" });
  const options = { toolCallId: "1", messages: [], context: {} } as never;
  const found = await tools.searchMemory.execute({ query: "where" }, options);
  assert.deepEqual(found, { memories: [{ id: "m1", text: "Asha lives in Pune." }], turns: [] });
  assert.equal(f.body(0).user_id, "asha");
  const stored = await tools.rememberThis.execute({ content: "I'm vegetarian" }, options);
  assert.deepEqual(stored, { stored: [{ relation: "NEW", status: "active" }] });
});

test("dot ids are refused before sending", async () => {
  const f = fake(json(MEMORY));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  // Awaiting the call is how it is used; the bad id never reaches fetch.
  await assert.rejects(async () => client.history(".."), /can't be used as an id/);
  assert.equal(f.calls.length, 0);
});

test("where is sent for search and listing", async () => {
  const where = { priority: { gte: 2 }, or: [{ status: "open" }, { due_at: { lt: "2027-01-01" } }] };
  const f = fake(json(SEARCH), json(SEARCH));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.search("refunds", { userId: "asha", where });
  await client.listMemories({ userId: "asha", where });
  assert.deepEqual(f.body(0).where, where);
  assert.deepEqual(f.body(1).where, where);
});

test("429 is a RateLimitError with retryAfter, and isn't retried", async () => {
  const limited = new Response(JSON.stringify({ detail: "rate limit" }), {
    status: 429, headers: { "content-type": "application/json", "retry-after": "12" },
  });
  const f = fake(limited);
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await assert.rejects(client.search("x", { userId: "asha" }), (error: unknown) => {
    assert.ok(error instanceof RateLimitError);
    assert.equal(error.status, 429);
    assert.equal(error.retryAfter, 12);
    return true;
  });
  assert.equal(f.calls.length, 1);
});

test("plain http to another host with a key warns once (SEC-008)", () => {
  const warned: string[] = [];
  const original = console.warn;
  console.warn = (message: string) => { warned.push(message); };
  try {
    new MemoryLayer({ apiKey: "mr_x_y", baseUrl: "http://memory.example.com" });
    new MemoryLayer({ apiKey: "mr_x_y", baseUrl: "http://localhost:8000" });
    new MemoryLayer({ apiKey: "mr_x_y", baseUrl: "http://127.0.0.1:8000" });
    new MemoryLayer({ apiKey: "mr_x_y", baseUrl: "https://memory.example.com" });
  } finally {
    console.warn = original;
  }
  assert.equal(warned.length, 1);
  assert.match(warned[0] ?? "", /https/);
});

// --- documents and connectors ------------------------------------------------------

const INGEST = {
  document_id: "d1", version_id: "v1", version: 1, status: "added", chunks: 2, chunks_quarantined: 0,
  facts: null, facts_flagged: 0, facts_reverted: 0, chunks_pending: 0,
};
const CONNECTOR = {
  id: "c1", type: "url", name: "Help centre", user_id: "asha", agent_id: null, session_id: null,
  status: "active", created_by: "key:a", created_at: "2026-12-10T00:00:00Z", last_sync_at: null,
  last_sync: null, documents: {},
};

test("addDocument sends text as JSON with the API's names", async () => {
  const f = fake(json(INGEST));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  const result = await client.addDocument("Refunds take 14 days.", {
    userId: "asha", title: "Policy", externalId: "https://acme.test/refunds", extractFacts: false,
    expiresAt: new Date("2027-01-01T00:00:00Z"), connectorId: "c1",
  });
  assert.equal(f.calls[0]!.url, "https://mem.test/documents");
  assert.deepEqual(f.body(), {
    user_id: "asha", title: "Policy", external_id: "https://acme.test/refunds", extract_facts: false,
    expires_at: "2027-01-01T00:00:00.000Z", connector_id: "c1", text: "Refunds take 14 days.",
  });
  assert.equal(result.status, "added");
});

test("addDocument uploads a file as a form, without a JSON content type", async () => {
  const f = fake(json(INGEST));
  const client = new MemoryLayer({ apiKey: "mr_a_b", baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.addDocument(
    { data: new TextEncoder().encode("%PDF-1.4"), filename: "policy.pdf", contentType: "application/pdf" },
    { userId: "asha", metadata: { team: "support" }, extractFacts: true },
  );
  const init = f.calls[0]!.init;
  const headers = init.headers as Record<string, string>;
  assert.equal(headers["content-type"], undefined); // fetch adds the multipart boundary
  assert.equal(headers.authorization, "Bearer mr_a_b");
  const form = init.body as FormData;
  assert.equal(form.get("user_id"), "asha");
  assert.equal(form.get("metadata"), '{"team":"support"}');
  assert.equal(form.get("extract_facts"), "true");
  const file = form.get("file") as File;
  assert.equal(file.name, "policy.pdf");
  assert.equal(file.type, "application/pdf");
  assert.equal(await file.text(), "%PDF-1.4");
});

test("search sends chunksK and includeSources, and leaves out chunks_k when 0", async () => {
  const f = fake(json({ ...SEARCH, chunks: [] }), json(SEARCH));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  const result = await client.search("refunds", { userId: "asha", chunksK: 3, includeSources: ["chunks"] });
  await client.search("refunds", { userId: "asha", chunksK: 0 });
  assert.deepEqual(f.body(0), { user_id: "asha", query: "refunds", chunks_k: 3, include_sources: ["chunks"] });
  assert.deepEqual(f.body(1), { user_id: "asha", query: "refunds" });
  assert.deepEqual(result.chunks, []);
});

test("documents, document and deleteDocument", async () => {
  const f = fake(json([]), json({ id: "d1", versions: [], chunks: [], audit: [] }), json({ document_id: "d1" }));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.documents("acme:asha", { limit: 5, includeForgotten: true });
  await client.document("d1");
  await client.deleteDocument("d1", "poisoned", { dryRun: true });
  assert.equal(f.calls[0]!.url, "https://mem.test/documents?user_id=acme%3Aasha&limit=5&include_forgotten=true");
  assert.equal(f.calls[1]!.url, "https://mem.test/documents/d1");
  assert.equal(f.calls[2]!.init.method, "DELETE");
  assert.deepEqual(f.body(2), { reason: "poisoned", dry_run: true });
});

test("revert can name documents", async () => {
  const f = fake(json({ reverted: [] }));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.revert("asha", { documentIds: ["d1"] }, "bad upload");
  assert.deepEqual(f.body(), { document_ids: ["d1"], reason: "bad upload" });
});

test("connectors: create, list, pause, resume, sync runs and disconnect", async () => {
  const receipt = { receipt_id: "r1", connector_id: "c1", forget: true, dry_run: false, audit_seq: 9, chain_head: "ab" };
  const f = fake(
    json(CONNECTOR, 201), json([CONNECTOR]), json(CONNECTOR), json(CONNECTOR), json(CONNECTOR),
    json(CONNECTOR), json(receipt),
  );
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await client.createConnector("url", "Help centre", { userId: "asha" });
  await client.connectors("asha", { includeDisconnected: true });
  await client.connector("c1");
  await client.pauseConnector("c1");
  await client.resumeConnector("c1");
  await client.reportSyncRun("c1", { startedAt: new Date("2026-12-10T00:00:00Z"), finishedAt: "2026-12-10T00:01:00Z", added: 2 });
  const done = await client.disconnectConnector("c1", "ticket 42", { forget: true });

  assert.deepEqual(f.body(0), { user_id: "asha", type: "url", name: "Help centre" });
  assert.equal(f.calls[1]!.url, "https://mem.test/connectors?user_id=asha&include_disconnected=true");
  assert.deepEqual(f.calls.slice(2, 5).map((c) => [c.init.method, c.url]), [
    ["GET", "https://mem.test/connectors/c1"],
    ["POST", "https://mem.test/connectors/c1/pause"],
    ["POST", "https://mem.test/connectors/c1/resume"],
  ]);
  assert.deepEqual(f.body(5), {
    started_at: "2026-12-10T00:00:00.000Z", finished_at: "2026-12-10T00:01:00Z",
    added: 2, updated: 0, deleted: 0, skipped: 0, failed: 0,
  });
  assert.equal(f.calls[6]!.url, "https://mem.test/connectors/c1/disconnect");
  assert.deepEqual(f.body(6), { reason: "ticket 42", forget: true, dry_run: false });
  assert.equal(done.audit_seq, 9);
});

test("a paused connector's 409 and a wrong scope's 422 keep their classes", async () => {
  const f = fake(json({ detail: "the connector is paused" }, 409), json({ detail: "scope" }, 422));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  await assert.rejects(client.addDocument("x", { userId: "asha", connectorId: "c1" }), ConflictError);
  await assert.rejects(client.addDocument("x", { userId: "bob", connectorId: "c1" }), InvalidRequestError);
});

test("project is sent by add, search and prefetch, and left out without one", async () => {
  const added = () => json({ changes: [], facts_extracted: 0, facts_dropped: 0 });
  const prefetch = () => json({ user_id: "ani", open_commitments: [], open_complaints: [], to_confirm: [], recent_facts: [], took_ms: 1 });
  const f = fake(added(), added(), json(SEARCH), prefetch(), prefetch());
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  const project = "github.com/team/api";

  await client.add("we use Go", { userId: "ani", project });
  await client.add("we use Go", { userId: "ani" });
  await client.search("language", { userId: "ani", project });
  await client.prefetch("ani", { project });
  await client.prefetch("ani");

  assert.equal(f.body(0).project, project);
  assert.equal("project" in f.body(1), false);
  assert.equal(f.body(2).project, project);
  assert.equal(f.calls[3]!.url, "https://mem.test/scopes/ani/prefetch?project=github.com%2Fteam%2Fapi");
  assert.equal(f.calls[4]!.url, "https://mem.test/scopes/ani/prefetch");
});

test("documents and audit entries page by the X-Next-Cursor header", async () => {
  const page = (data: unknown, cursor?: string) =>
    new Response(JSON.stringify(data), { status: 200, headers: { "content-type": "application/json", ...(cursor ? { "x-next-cursor": cursor } : {}) } });
  const f = fake(page([{ id: "d1" }], "c1"), page([{ id: "d2" }]), page([{ seq: 3 }], "e1"));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });

  const first = await client.documents("asha", { limit: 1 });
  assert.equal(first.nextCursor, "c1");
  assert.ok(Array.isArray(first));
  const last = await client.documents("asha", { limit: 1, cursor: first.nextCursor! });
  assert.equal(last.nextCursor, null);
  assert.equal(new URL(f.calls[1]!.url).searchParams.get("cursor"), "c1");
  assert.equal(new URL(f.calls[0]!.url).searchParams.has("cursor"), false);

  const entries = await client.auditEntries("asha", { cursor: "e0" });
  assert.equal(entries.nextCursor, "e1");
  assert.equal(new URL(f.calls[2]!.url).searchParams.get("cursor"), "e0");
});

test("users and turns send a cursor and read next_cursor from the body", async () => {
  const f = fake(json({ users: [], truncated: true, next_cursor: "u1" }), json({ user_id: "asha", turns: [], truncated: false, withheld: 0, next_cursor: null }));
  const client = new MemoryLayer({ baseUrl: "https://mem.test", fetch: f.fetchImpl });
  assert.equal((await client.users({ cursor: "u0" })).next_cursor, "u1");
  assert.equal((await client.turns("asha", { cursor: "t0" })).next_cursor, null);
  assert.deepEqual(f.calls.map((c) => new URL(c.url).searchParams.get("cursor")), ["u0", "t0"]);
});
