# memory-layer-client (TypeScript)

TypeScript client for [memory_layer](https://github.com/anish891/memory-layer), a self-hosted
memory layer for AI agents where every memory has a source, a version history and a score
breakdown, and forgetting a user returns a receipt.

No dependencies: it uses the platform's `fetch` (Node 20+, Bun, Deno, edge runtimes).
Use it from a server, not a web page: the API sends no CORS headers, and an API key
in browser code is readable by anyone using the page.

```bash
npm install memory-layer-client
```

Not on npm yet: until it is, build it from a checkout (`npm ci && npm run build` in
`clients/typescript`) and install that folder.

```ts
import { MemoryLayer } from "memory-layer-client";

const client = new MemoryLayer({ apiKey: "mr_...", baseUrl: "http://localhost:8000" });
// or set MEMORY_LAYER_API_KEY / MEMORY_LAYER_API_URL and call new MemoryLayer()

await client.add("I moved to Pune last month.", { userId: "asha" });

const result = await client.search("where does she live", { userId: "asha", k: 5 });
for (const hit of result.hits) console.log(hit.memory.text, hit.breakdown?.score);

const why = await client.explain(result.hits[0]!.memory.id); // sources, versions, conflicts

// Documents: versioned, cut into chunks, facts held unconfirmed (they're external).
const doc = await client.addDocument("Refunds take 14 days.", { userId: "asha", title: "Refund policy" });
const withPassages = await client.search("refund time", { userId: "asha", chunksK: 3 });
console.log(withPassages.chunks?.[0]?.chunk.text);
await client.deleteDocument(doc.document_id, "replaced by the 2027 policy"); // reverts what it alone taught
```

## Vercel AI SDK

```ts
import { generateText } from "ai";
import { memoryLayerTools } from "memory-layer-client/ai";

const { text } = await generateText({
  model,
  prompt: "What do you remember about my travel plans?",
  tools: memoryLayerTools({ client, userId: "asha" }),
});
```

`searchMemory` and `rememberThis` are scoped to one user. Search results flag memories
that are uncertain (`conflicted`), unconfirmed, or came from a tool or document, so the
model can treat them with care. `ai` and `zod` are optional peer dependencies, needed only
for this entry point.

## Methods

`add` (with `observedAt` to date an imported past conversation), `addFacts`, `search` (with `turnsK`, `chunksK` for document passages, `includeSources`, `asOf`, `validAt`, `trust`, `includeQuarantined`, `where`),
`listMemories`, `batchSearch`, `explain`, `history`, `confirm`, `release`, `reject`, `update`,
`closeItem`, `importSource`, `imports`, `revertImports` (bring in an email thread, page or file
and undo it by source), `users`, `turns` (the conversation as kept after screening, with each
message's memories), `prefetch`, `profile`, `refreshProfile`, `forget`, `forgetMemory`, `forgetSession`, `revert`, `recordEvent`,
`auditEntries`, `verifyAudit`, `health`.

Documents: `addDocument` (text, or a file as `{ data, filename, contentType }`),
`documents`, `document`, `deleteDocument`; `revert` takes `documentIds`. Connectors (outside
programs that push documents; the server keeps no credentials): `createConnector`,
`connectors`, `connector`, `pauseConnector`, `resumeConnector`, `reportSyncRun`,
`disconnectConnector` (with `forget` to erase everything it taught, returning one receipt).

Errors are `MemoryLayerError` subclasses: `AuthenticationError` (401),
`PermissionDeniedError` (403), `NotFoundError` (404), `ConflictError` (409),
`InvalidRequestError` (422), `RateLimitError` (429, with `retryAfter`), `UpstreamError` (502), `ServiceUnavailableError` (503), each
with `status` and `detail`, and `APIConnectionError`. Only requests that never reached the
server are retried, so `add` is never sent twice.

## Paging

`users`, `turns`, `documents` and `auditEntries` stop at their `limit`. Pass the result's
cursor back as `cursor` for the next page: `next_cursor` on `users` and `turns`,
`nextCursor` on the arrays `documents` and `auditEntries` return. It is null on the last
page.

## License

Apache License 2.0.
