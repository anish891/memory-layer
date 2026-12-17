// memory-layer-client: talks to a memory_layer server over HTTP. No dependencies; uses the
// platform's fetch (Node 18+, Deno, Bun, browsers, edge runtimes).

import type {
  AddResult,
  AuditEntry,
  ChainReport,
  Connector,
  ConnectorReceipt,
  Conversation,
  DeleteReceipt,
  DocumentDetail,
  DocumentFile,
  DocumentOptions,
  DocumentSummary,
  Page,
  Explanation,
  Fact,
  ForgetReceipt,
  MemoryForgetReceipt,
  SessionForgetReceipt,
  History,
  ImportRecord,
  ImportResult,
  ImportSource,
  IngestResult,
  ListOptions,
  Memory,
  Message,
  Prefetch,
  Profile,
  RevertCriteria,
  RevertReport,
  Scope,
  SearchOptions,
  SearchResult,
  SyncRun,
  UserList,
} from "./types.js";

export type * from "./types.js";

export const VERSION = "0.11.0";
const DEFAULT_BASE_URL = "http://localhost:8000";
// add waits on the server's LLM, which can be slow on free models.
const DEFAULT_TIMEOUT_MS = 120_000;

/** Every error this client throws. */
export class MemoryLayerError extends Error {
  override name = "MemoryLayerError";
}

/** The server couldn't be reached, or didn't answer in time. */
export class APIConnectionError extends MemoryLayerError {
  override name = "APIConnectionError";
}

/** The server answered with an error status; `detail` is its explanation. */
export class APIStatusError extends MemoryLayerError {
  override name = "APIStatusError";
  readonly status: number;
  readonly detail: unknown;
  constructor(status: number, detail: unknown) {
    super(`memory_layer API returned ${status}: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`);
    this.status = status;
    this.detail = detail;
  }
}
export class AuthenticationError extends APIStatusError {
  override name = "AuthenticationError";
}
export class PermissionDeniedError extends APIStatusError {
  override name = "PermissionDeniedError";
}
export class NotFoundError extends APIStatusError {
  override name = "NotFoundError";
}
export class ConflictError extends APIStatusError {
  override name = "ConflictError";
}
export class InvalidRequestError extends APIStatusError {
  override name = "InvalidRequestError";
}
/** 429: too many requests (or LLM-backed requests) a minute for this key. */
export class RateLimitError extends APIStatusError {
  override name = "RateLimitError";
  /** Seconds the server asked you to wait, from Retry-After. */
  readonly retryAfter: number | undefined;
  constructor(status: number, detail: unknown, retryAfter?: number) {
    super(status, detail);
    this.retryAfter = retryAfter;
  }
}
export class UpstreamError extends APIStatusError {
  override name = "UpstreamError";
}
export class ServiceUnavailableError extends APIStatusError {
  override name = "ServiceUnavailableError";
}

const BY_STATUS: Record<number, typeof APIStatusError> = {
  401: AuthenticationError,
  403: PermissionDeniedError,
  404: NotFoundError,
  409: ConflictError,
  422: InvalidRequestError,
  429: RateLimitError,
  502: UpstreamError,
  503: ServiceUnavailableError,
};

export interface ClientOptions {
  /** Defaults to MEMORY_LAYER_API_KEY. Not needed if the server runs with auth off. */
  apiKey?: string;
  /** Defaults to MEMORY_LAYER_API_URL, then http://localhost:8000. */
  baseUrl?: string;
  timeoutMs?: number;
  /** Retries when the connection fails before the request is sent. Default 2. */
  maxRetries?: number;
  fetch?: typeof fetch;
}

function env(name: string): string | undefined {
  const g = globalThis as { process?: { env?: Record<string, string | undefined> } };
  return g.process?.env?.[name];
}

function clean<T extends Record<string, unknown>>(body: T): Partial<T> {
  return Object.fromEntries(Object.entries(body).filter(([, v]) => v !== undefined)) as Partial<T>;
}

function iso(value: string | Date | undefined): string | undefined {
  return value instanceof Date ? value.toISOString() : value;
}

function scope(s: Scope) {
  return clean({ user_id: s.userId, agent_id: s.agentId, session_id: s.sessionId });
}

function filters(o: SearchOptions & ListOptions) {
  return clean({
    ...scope(o),
    k: o.k,
    include_history: o.includeHistory,
    include_unconfirmed: o.includeUnconfirmed,
    include_quarantined: o.includeQuarantined,
    kinds: o.kinds,
    open_items_only: o.openItemsOnly,
    metadata: o.metadata,
    where: o.where,
    trust: o.trust,
    as_of: iso(o.asOf),
    valid_at: iso(o.validAt),
    sensitivity: o.sensitivity,
    exclude_sensitivity: o.excludeSensitivity,
    project: o.project,
  });
}

/** One URL path segment. encodeURIComponent leaves "." alone, and an id of "." or
 * ".." would be resolved as a path step, sending the request (and the key) elsewhere. */
function seg(value: string): string {
  if (value === "" || value === "." || value === "..") {
    throw new Error(`${JSON.stringify(value)} can't be used as an id in a URL path`);
  }
  return encodeURIComponent(value);
}

/** The key travels in a header: over plain http to another machine, anyone on the
 *  path can read it. Loopback is fine (a local server or an SSH tunnel). */
function warnIfClearText(baseUrl: string): void {
  let url: URL;
  try {
    url = new URL(baseUrl);
  } catch {
    return; // fetch reports a bad URL on the first request
  }
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, "");
  const local =
    host === "localhost" || host === "::1" || host.startsWith("127.") || host.endsWith(".localhost");
  if (url.protocol === "http:" && !local) {
    console.warn(
      `memory_layer: sending an API key over plain http to ${host}: use https (put a TLS proxy in front of memory_layer)`,
    );
  }
}

export class MemoryLayer {
  readonly baseUrl: string;
  private readonly apiKey: string | undefined;
  private readonly timeoutMs: number;
  private readonly maxRetries: number;
  private readonly fetchImpl: typeof fetch;

  constructor(options: ClientOptions = {}) {
    this.apiKey = options.apiKey ?? env("MEMORY_LAYER_API_KEY");
    this.baseUrl = (options.baseUrl ?? env("MEMORY_LAYER_API_URL") ?? DEFAULT_BASE_URL).replace(/\/+$/, "");
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.maxRetries = options.maxRetries ?? 2;
    this.fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
    if (this.apiKey) warnIfClearText(this.baseUrl);
  }

  // --- memories -------------------------------------------------------------------

  /** Extract facts from conversation turns and reconcile them with what's stored.
   *  A string is one user turn. Give at least one of userId, agentId, sessionId.
   *  observedAt: when the conversation took place, for messages without a timestamp
   *  (defaults to now); set it when importing past conversations. project (e.g.
   *  "github.com/owner/repo"): tag the facts learned with it, and compare them only
   *  with that project's memories and those in no project. idempotencyKey: send the
   *  same one when retrying this add (after a timeout, say): if the first finished,
   *  its answer comes back instead of a second extraction. */
  add(
    messages: string | Message[],
    s: Scope & { observedAt?: Date | string; project?: string; idempotencyKey?: string },
  ): Promise<AddResult> {
    const list = typeof messages === "string" ? [{ role: "user", content: messages }] : messages;
    const observed = s.observedAt instanceof Date ? s.observedAt.toISOString() : s.observedAt;
    return this.request(
      "POST",
      "/memories/add",
      {
        ...scope(s),
        messages: list,
        ...(observed ? { observed_at: observed } : {}),
        ...(s.project ? { project: s.project } : {}),
      },
      s.idempotencyKey ? { "idempotency-key": s.idempotencyKey } : {},
    );
  }

  /** Store facts you extracted yourself; they're still compared with existing memories. */
  addFacts(facts: Fact[], s: Scope & { project?: string }): Promise<AddResult> {
    return this.request("POST", "/memories/add", {
      ...scope(s),
      facts,
      ...(s.project ? { project: s.project } : {}),
    });
  }

  /** Memories ranked for a query, best first, each with its score breakdown. */
  search(query: string, options: SearchOptions = {}): Promise<SearchResult> {
    return this.request("POST", "/memories/search", {
      ...filters(options),
      query,
      ...clean({
        turns_k: options.turnsK,
        // Left out when 0, so the request (and the answer) is what it was before chunks.
        chunks_k: options.chunksK || undefined,
        include_sources: options.includeSources,
      }),
    });
  }

  /** Memories matching filters, without ranking. */
  listMemories(options: ListOptions = {}): Promise<SearchResult> {
    return this.request("POST", "/memories/search", {
      ...filters(options),
      ...clean({ order_by: options.orderBy }),
    });
  }

  /** Several named searches in one round trip; each value uses the API's own field names. */
  async batchSearch(queries: Record<string, Record<string, unknown>>): Promise<Record<string, SearchResult>> {
    const body = { queries: Object.entries(queries).map(([name, q]) => ({ ...q, name })) };
    const result = await this.request<{ results: Record<string, SearchResult> }>("POST", "/memories/batch-search", body);
    return result.results;
  }

  explain(memoryId: string): Promise<Explanation> {
    return this.request("GET", `/memories/${seg(memoryId)}/explain`);
  }

  /** accesses: how many of the newest ACCESS entries to include (server default 20, at most 500). */
  history(memoryId: string, options: { accesses?: number } = {}): Promise<History> {
    const query = options.accesses === undefined ? "" : `?accesses=${options.accesses}`;
    return this.request("GET", `/memories/${seg(memoryId)}/history${query}`);
  }

  /** Confirm an unconfirmed fact, or settle a conflict in favour of this memory. A quarantined fact is released with release(). */
  confirm(memoryId: string, options: { sourceMessageId?: string; sourceExcerpt?: string; actor?: string } = {}): Promise<Memory> {
    return this.request("POST", `/memories/${seg(memoryId)}/confirm`, clean({
      source_message_id: options.sourceMessageId,
      source_excerpt: options.sourceExcerpt,
      actor: options.actor,
    }));
  }

  /** Admin keys only: release a quarantined fact after review. It is compared with current memories first; returns the memory now believed. */
  release(memoryId: string, options: { actor?: string } = {}): Promise<Memory> {
    return this.request("POST", `/memories/${seg(memoryId)}/release`, clean({ actor: options.actor }));
  }

  /** Discard an unconfirmed or quarantined fact. */
  reject(memoryId: string, options: { actor?: string } = {}): Promise<Memory> {
    return this.request("POST", `/memories/${seg(memoryId)}/reject`, clean({ actor: options.actor }));
  }

  /** Change metadata (a key set to null is removed) or expiry (null clears it). */
  update(
    memoryId: string,
    changes: { metadata?: Record<string, unknown>; expiresAt?: string | Date | null; actor?: string; reason?: string },
  ): Promise<Memory> {
    const body: Record<string, unknown> = clean({ metadata: changes.metadata, actor: changes.actor, reason: changes.reason });
    if ("expiresAt" in changes) body.expires_at = changes.expiresAt === null ? null : iso(changes.expiresAt);
    return this.request("PATCH", `/memories/${seg(memoryId)}`, body);
  }

  /** Mark a commitment done or a complaint resolved. */
  closeItem(memoryId: string, note?: string): Promise<Memory> {
    return this.request("POST", `/memories/${seg(memoryId)}/close`, clean({ note }));
  }

  // --- users ----------------------------------------------------------------------

  /** project: only that project's memories and those in no project. */
  prefetch(userId: string, options: { project?: string } = {}): Promise<Prefetch> {
    const query = options.project ? `?${new URLSearchParams({ project: options.project })}` : "";
    return this.request("GET", `/scopes/${seg(userId)}/prefetch${query}`);
  }

  /** Users with current memories, most recently active first (an agent key sees only its own). */
  /** Import one version of a source (an email thread, a page, a file) about a user,
   *  through the normal write path. The same version again is skipped; a new version
   *  extracts only messages not imported before. */
  importSource(userId: string, source: ImportSource): Promise<ImportResult> {
    return this.request("POST", "/imports", clean({
      user_id: userId,
      source_id: source.sourceId,
      kind: source.kind,
      version: source.version,
      messages: source.messages,
      document: source.document,
      observed_at: iso(source.observedAt),
    }));
  }

  /** What was imported about a user, newest first. */
  imports(userId: string, options: { kind?: string; sourceId?: string; limit?: number } = {}): Promise<ImportRecord[]> {
    const params = new URLSearchParams(clean({
      user_id: userId,
      kind: options.kind,
      source_id: options.sourceId,
      limit: options.limit?.toString(),
    }) as Record<string, string>);
    return this.request("GET", `/imports?${params}`);
  }

  /** Undo what a source, or every source of a kind, taught about a user. A dry run unless dryRun is false. */
  revertImports(userId: string, which: { sourceId?: string; kind?: string }, reason: string, options: { dryRun?: boolean } = {}): Promise<RevertReport> {
    return this.request("POST", "/imports/revert", clean({
      user_id: userId,
      source_id: which.sourceId,
      kind: which.kind,
      reason,
      dry_run: options.dryRun ?? true,
    }));
  }

  /** Users with current memories, most recently active first. For the next page,
   *  pass the result's `next_cursor` as `cursor`. */
  users(options: { contains?: string; limit?: number; cursor?: string } = {}): Promise<UserList> {
    const params = new URLSearchParams(clean({ contains: options.contains, limit: options.limit?.toString(), cursor: options.cursor }) as Record<string, string>);
    return this.request("GET", `/scopes?${params}`);
  }

  /** The user's conversation as kept: the newest turns, oldest first, after
   *  sensitive-data screening, each with the memories it led to. For reviewers and
   *  consoles; agents should use search. Audited as a read. For older turns, pass
   *  the result's `next_cursor` as `cursor`. */
  turns(userId: string, options: { limit?: number; cursor?: string } = {}): Promise<Conversation> {
    const params = new URLSearchParams(clean({ limit: String(options.limit ?? 200), cursor: options.cursor }) as Record<string, string>);
    return this.request("GET", `/scopes/${seg(userId)}/turns?${params}`);
  }

  profile(userId: string): Promise<Profile> {
    return this.request("GET", `/scopes/${seg(userId)}/profile`);
  }

  refreshProfile(userId: string): Promise<Profile> {
    return this.request("POST", `/scopes/${seg(userId)}/profile/refresh`);
  }

  /** Erase everything remembered about a user. Keep the receipt. */
  forget(userId: string, reason: string): Promise<ForgetReceipt> {
    return this.request("POST", `/scopes/${seg(userId)}/forget`, { reason });
  }

  /** Forget what a session stored with no user id (an anonymous chat, a call before the caller was identified). Admin keys only. */
  forgetSession(sessionId: string, reason: string, options: { agentId?: string } = {}): Promise<SessionForgetReceipt> {
    return this.request("POST", `/sessions/${seg(sessionId)}/forget`, {
      reason,
      ...(options.agentId ? { agent_id: options.agentId } : {}),
    });
  }

  /** Forget one memory, not the whole user: it and its versions (versions "this" for only this one), the observations drawn from them, and the messages they came from (sources false keeps those). Needs erase access. */
  forgetMemory(
    memoryId: string,
    reason: string,
    options: { versions?: "all" | "this"; sources?: boolean } = {},
  ): Promise<MemoryForgetReceipt> {
    return this.request("POST", `/memories/${seg(memoryId)}/forget`, {
      reason,
      versions: options.versions ?? "all",
      sources: options.sources ?? true,
    });
  }

  /** Undo what some sources taught memory_layer (a poisoned document, a session...). */
  revert(userId: string, criteria: RevertCriteria, reason: string, options: { dryRun?: boolean } = {}): Promise<RevertReport> {
    return this.request("POST", `/scopes/${seg(userId)}/revert`, clean({
      source_message_ids: criteria.sourceMessageIds,
      session_id: criteria.sessionId,
      since: iso(criteria.since),
      until: iso(criteria.until),
      trust: criteria.trust,
      document_ids: criteria.documentIds,
      reason,
      dry_run: options.dryRun,
    }));
  }

  // --- documents ------------------------------------------------------------------

  /** Give memory_layer a document to read: its text, or a file. It is versioned by
   *  content, cut into searchable chunks and, unless extractFacts is false, facts are
   *  learned from it (held unconfirmed: documents are external). externalId makes a
   *  re-send of the same source a new version. */
  addDocument(document: string | DocumentFile, options: DocumentOptions): Promise<IngestResult> {
    const fields = clean({
      ...scope(options),
      title: options.title,
      external_id: options.externalId,
      metadata: options.metadata,
      trust: options.trust,
      expires_at: iso(options.expiresAt),
      connector_id: options.connectorId,
      extract_facts: options.extractFacts,
      actor: options.actor,
    });
    if (typeof document === "string") {
      return this.request("POST", "/documents", { ...fields, text: document });
    }
    const form = new FormData();
    for (const [key, value] of Object.entries(fields)) {
      form.append(key, typeof value === "string" ? value : JSON.stringify(value));
    }
    const { data, filename, contentType } = document;
    const type = contentType ?? (data instanceof Blob ? data.type : "");
    const blob = data instanceof Blob && !contentType ? data : new Blob([data as BlobPart], { type });
    form.append("file", blob, filename);
    return this.request("POST", "/documents", form);
  }

  /** A user's documents, most recently changed first. An array; its `nextCursor`,
   *  passed as `cursor`, gets the next page. */
  documents(userId: string, options: { limit?: number; includeForgotten?: boolean; cursor?: string } = {}): Promise<Page<DocumentSummary>> {
    const params = new URLSearchParams(clean({
      user_id: userId,
      limit: options.limit?.toString(),
      include_forgotten: options.includeForgotten?.toString(),
      cursor: options.cursor,
    }) as Record<string, string>);
    return this.request("GET", `/documents?${params}`, undefined, {}, true);
  }

  /** A document's versions, chunk offsets (never their text) and audit entries. */
  document(documentId: string): Promise<DocumentDetail> {
    return this.request("GET", `/documents/${seg(documentId)}`);
  }

  /** Delete a document: facts it alone taught are reverted (what they replaced comes
   *  back); facts with other sources stay. Keep the receipt. */
  deleteDocument(documentId: string, reason: string, options: { dryRun?: boolean } = {}): Promise<DeleteReceipt> {
    return this.request("DELETE", `/documents/${seg(documentId)}`, { reason, dry_run: options.dryRun ?? false });
  }

  // --- connectors -----------------------------------------------------------------

  /** Record a connector that will push documents with its id. Its credentials stay
   *  with it: the server keeps none. name is kept in history: no personal details. */
  createConnector(type: string, name: string, s: Scope): Promise<Connector> {
    return this.request("POST", "/connectors", { ...scope(s), type, name });
  }

  connectors(userId: string, options: { includeDisconnected?: boolean; limit?: number } = {}): Promise<Connector[]> {
    const params = new URLSearchParams(clean({
      user_id: userId,
      include_disconnected: options.includeDisconnected?.toString(),
      limit: options.limit?.toString(),
    }) as Record<string, string>);
    return this.request("GET", `/connectors?${params}`);
  }

  connector(connectorId: string): Promise<Connector> {
    return this.request("GET", `/connectors/${seg(connectorId)}`);
  }

  /** Refuse the connector's documents until it is resumed. */
  pauseConnector(connectorId: string): Promise<Connector> {
    return this.request("POST", `/connectors/${seg(connectorId)}/pause`);
  }

  resumeConnector(connectorId: string): Promise<Connector> {
    return this.request("POST", `/connectors/${seg(connectorId)}/resume`);
  }

  /** Record what a run did, as counts. */
  reportSyncRun(connectorId: string, run: SyncRun): Promise<Connector> {
    return this.request("POST", `/connectors/${seg(connectorId)}/sync-runs`, {
      started_at: iso(run.startedAt),
      finished_at: iso(run.finishedAt),
      added: run.added ?? 0,
      updated: run.updated ?? 0,
      deleted: run.deleted ?? 0,
      skipped: run.skipped ?? 0,
      failed: run.failed ?? 0,
    });
  }

  /** Stop a connector; with forget, also undo and erase everything it taught. Returns
   *  one receipt. Revoke the connector's own credentials where it runs. */
  disconnectConnector(
    connectorId: string,
    reason: string,
    options: { forget?: boolean; dryRun?: boolean } = {},
  ): Promise<ConnectorReceipt> {
    return this.request("POST", `/connectors/${seg(connectorId)}/disconnect`, {
      reason,
      forget: options.forget ?? false,
      dry_run: options.dryRun ?? false,
    });
  }

  // --- audit ----------------------------------------------------------------------

  recordEvent(event: { action: string; actor: string; userId?: string; memoryId?: string; reason?: string; payload?: Record<string, unknown> }): Promise<AuditEntry> {
    return this.request("POST", "/audit/events", clean({
      action: event.action,
      actor: event.actor,
      user_id: event.userId,
      memory_id: event.memoryId,
      reason: event.reason,
      payload: event.payload,
    }));
  }

  /** Newest first: what the log records about one user. An array; its `nextCursor`,
   *  passed as `cursor`, gets older entries. */
  auditEntries(userId: string, options: { action?: string; limit?: number; cursor?: string } = {}): Promise<Page<AuditEntry>> {
    const params = new URLSearchParams(clean({ user_id: userId, action: options.action, limit: options.limit?.toString(), cursor: options.cursor }) as Record<string, string>);
    return this.request("GET", `/audit/entries?${params}`, undefined, {}, true);
  }

  /** Recompute the hash chain; with a forget receipt, also check it's still in the log. */
  verifyAudit(receipt?: Pick<ForgetReceipt, "audit_seq" | "chain_head">): Promise<ChainReport> {
    const query = receipt ? `?anchor_seq=${receipt.audit_seq}&anchor_hash=${receipt.chain_head}` : "";
    return this.request("GET", `/audit/verify${query}`);
  }

  health(): Promise<{ status: string; version: string; graph_enabled: boolean }> {
    return this.request("GET", "/health");
  }

  // --- transport ------------------------------------------------------------------

  // paged: an array whose next page the X-Next-Cursor header names (Page<T>).
  private async request<T>(method: string, path: string, body?: unknown, extra: Record<string, string> = {}, paged = false): Promise<T> {
    // A form sets its own content type (with the multipart boundary).
    const form = body instanceof FormData;
    const headers: Record<string, string> = { ...(form ? {} : { "content-type": "application/json" }), ...extra };
    if (this.apiKey) headers.authorization = `Bearer ${this.apiKey}`;
    let response: Response | undefined;
    for (let attempt = 0; ; attempt++) {
      try {
        response = await this.fetchImpl(this.baseUrl + path, {
          method,
          headers,
          body: body === undefined ? undefined : form ? body : JSON.stringify(body),
          signal: AbortSignal.timeout(this.timeoutMs),
        });
        break;
      } catch (error) {
        // Only failures before anything was sent are retried (fetch throws a TypeError
        // for those), so a retry can't store the same conversation twice.
        const notSent = error instanceof TypeError;
        if (!notSent || attempt >= this.maxRetries) {
          throw new APIConnectionError(`memory_layer API unreachable: ${(error as Error).message}`, { cause: error });
        }
        await new Promise((resolve) => setTimeout(resolve, Math.min(500 * 2 ** attempt, 8000)));
      }
    }
    if (!response.ok) {
      let detail: unknown = response.statusText;
      try {
        const json = (await response.json()) as { detail?: unknown };
        detail = json.detail ?? json;
      } catch {
        // not JSON
      }
      if (response.status === 429) {
        const wait = Number(response.headers.get("retry-after"));
        throw new RateLimitError(429, detail, Number.isFinite(wait) && wait > 0 ? wait : undefined);
      }
      const ErrorClass = BY_STATUS[response.status] ?? APIStatusError;
      throw new ErrorClass(response.status, detail);
    }
    const data = (await response.json()) as T;
    if (paged && Array.isArray(data)) {
      (data as unknown as { nextCursor: string | null }).nextCursor = response.headers.get("x-next-cursor");
    }
    return data;
  }
}
