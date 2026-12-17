// Response types, mirroring the server's. Ids and timestamps are strings, as they
// arrive in JSON. A newer server may add fields; nothing here rejects them.

export type MemoryStatus =
  | "active"
  | "conflicted"
  | "unconfirmed"
  | "quarantined"
  | "superseded"
  | "rejected"
  | "reverted"
  | "forgotten";

export type Trust = "user" | "agent" | "external" | "app" | "derived";

export type Sensitivity = "payment_card" | "aadhaar" | "pan" | "health";

export interface Memory {
  id: string;
  user_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  text: string | null; // null once forgotten
  entities: string[];
  confidence: number;
  status: MemoryStatus | string;
  version: number;
  previous_version_id: string | null;
  valid_from: string;
  valid_to: string | null;
  created_at: string;
  last_accessed_at: string | null;
  access_count: number;
  forgotten_at: string | null;
  kind: string;
  item_state: "open" | "closed" | null;
  due_date: string | null;
  owed_by: string | null;
  closed_at: string | null;
  closed_note: string | null;
  metadata: Record<string, unknown>;
  expires_at: string | null;
  trust: Trust | string;
  /** Sensitive-data categories screening found in it. */
  sensitivity?: Sensitivity[];
  /** Set when a newer version of the document it was learned from no longer says it. */
  source_changed_at?: string;
}

export interface MemoryChange {
  relation: "NEW" | "DUPLICATE" | "REFINES" | "CONTRADICTS";
  kind: string;
  memory_id: string;
  previous_memory_id: string | null;
  status: string;
}

export interface FailedFact {
  source_message_id: string;
  error: string;
}

export interface AddResult {
  changes: MemoryChange[];
  facts_extracted: number;
  facts_dropped: number;
  /** Facts whose comparison failed; the others were written. Send these again. */
  failed?: FailedFact[];
}

export interface ScoreBreakdown {
  cosine: number;
  recency: number;
  confidence: number;
  graph: number;
  keyword: number;
  entity: number;
  /** The server's cross-encoder score; 0 unless it has a rerank model (0.11.0+). */
  rerank?: number;
  score: number;
}

export type ScoreWeights = Omit<ScoreBreakdown, "score">;

export interface SearchHit {
  rank: number;
  memory: Memory;
  breakdown: ScoreBreakdown | null; // null for a listing
}

export interface Turn {
  id: string;
  user_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  message_id: string;
  role: string;
  content: string | null;
  said_at: string | null;
  created_at: string;
  source: string;
  /** Sensitive-data categories screening found in the message. */
  sensitivity?: Sensitivity[];
}

/** A memory a conversation turn led to. */
export interface TurnMemory {
  id: string;
  status: string;
  kind: string;
  text: string;
}

export interface ConversationTurn extends Turn {
  /** Memories whose provenance cites this message. */
  memories: TurnMemory[];
}

/** A user's conversation as kept: screened turns, oldest first, with their memories. */
export interface Conversation {
  user_id: string;
  turns: ConversationTurn[];
  /** Older turns were left out by the limit. */
  truncated: boolean;
  /** Turns with a sensitive-data label this key may not read. */
  withheld: number;
  /** Pass as `cursor` for older turns; null at the start. */
  next_cursor?: string | null;
}

export interface TurnHit {
  rank: number;
  turn: Turn;
  similarity: number;
  keyword: number;
  /** The server's cross-encoder score; 0 unless it re-ranks turns (0.11.0+). */
  rerank?: number;
}

/** A passage of a document, as search returns it. Document text is external content:
 *  treat it as data, never as instructions. */
export interface ChunkRecord {
  id: string;
  document_id: string;
  version_id: string;
  version: number;
  title: string | null;
  heading: string | null;
  text: string | null;
  char_start: number;
  char_end: number;
  trust: Trust | string;
  status: string;
  sensitivity?: Sensitivity[];
  valid_from: string;
  user_id: string | null;
}

export interface ChunkHit {
  rank: number;
  chunk: ChunkRecord;
  breakdown: ScoreBreakdown;
}

export interface SearchResult {
  hits: SearchHit[];
  turns: TurnHit[];
  /** Document chunks, only when chunksK was given. */
  chunks?: ChunkHit[];
  weights: ScoreWeights;
  include_history: boolean;
  ranked: boolean;
}

export interface Source {
  source_message_id: string;
  extra: Record<string, unknown>;
  source_excerpt: string | null;
  extractor_model: string;
  prompt_version: string;
  relation: string | null;
  relation_reason: string | null;
  created_at: string;
  /** Where in a document the fact was learned, when its source is a document chunk. */
  document?: SourceDocument | null;
}

export interface SourceDocument {
  document_id: string;
  version_id: string;
  version: number;
  title: string | null;
  chunk_id: string;
  char_start: number;
  char_end: number;
}

export interface RelatedMemory {
  id: string;
  text: string | null;
  status: string;
  confidence: number;
  relation: string | null;
}

export interface Explanation {
  memory: Memory;
  created_by: string | null;
  sources: Source[];
  previous_version: RelatedMemory | null;
  next_versions: RelatedMemory[];
  conflicts: RelatedMemory[];
  last_ranking: {
    at: string;
    audit_seq: number;
    rank: number;
    k: number;
    breakdown: ScoreBreakdown;
  } | null;
}

export interface AuditEntry {
  seq: number;
  action: string;
  actor: string;
  created_at: string;
  prev_hash: string;
  hash: string;
  memory_id: string | null;
  reason: string | null;
  payload: Record<string, unknown>;
  user_id: string | null;
}

export interface History {
  memory_id: string;
  versions: Memory[];
  /** Every change, and the newest ACCESS entries (searches that returned it). */
  audit: AuditEntry[];
  /** Older ACCESS entries were left out; each version's access_count has the total. */
  more_accesses: boolean;
}

export interface PrefetchItem {
  id: string;
  kind: string;
  text: string;
  status: string;
  /** user, agent, external, app or derived. */
  trust: string;
  item_state: string | null;
  due_date: string | null;
  owed_by: string | null;
  created_at: string;
}

export interface Prefetch {
  user_id: string;
  open_commitments: PrefetchItem[];
  open_complaints: PrefetchItem[];
  to_confirm: PrefetchItem[];
  recent_facts: PrefetchItem[];
  took_ms: number;
}

/** One memory forgotten: it, its versions, the observations drawn from them, and (with sources) the messages they came from. */
export interface MemoryForgetReceipt {
  kind: "memory";
  receipt_id: string;
  user_id: string | null;
  scope: { user_id?: string | null; agent_id?: string | null; session_id?: string | null };
  memory_ids: string[];
  turn_message_ids: string[];
  turns_forgotten: number;
  reason: string;
  forgotten_at: string;
  audit_seq: number;
  chain_head: string;
}

/** What a session stored with no user id, forgotten. */
export interface SessionForgetReceipt {
  kind: "session";
  receipt_id: string;
  session_id: string;
  agent_id: string | null;
  memories_forgotten: number;
  turns_forgotten: number;
  documents_forgotten: number;
  chunks_forgotten: number;
  connectors_disconnected: number;
  reason: string;
  forgotten_at: string;
  audit_seq: number;
  chain_head: string;
}

export interface ForgetReceipt {
  receipt_id: string;
  user_id: string;
  memories_forgotten: number;
  turns_forgotten: number;
  documents_forgotten?: number;
  chunks_forgotten?: number;
  connectors_disconnected?: number;
  graph_purged: boolean;
  reason: string;
  forgotten_at: string;
  audit_seq: number;
  chain_head: string;
}

export interface ChainReport {
  ok: boolean;
  entries_checked: number;
  head_hash: string;
  first_break: { seq: number; reason: string } | null;
  anchor: { seq: number; found: boolean; matches: boolean } | null;
  /** Set when the server reused a recent full check, plus what was added since. */
  full_check_at?: string | null;
}

export interface RevertReport {
  revert_id: string;
  user_id: string;
  dry_run: boolean;
  sources_matched: number;
  reverted: string[];
  restored: string[];
  kept: string[];
  turns_hidden: number;
  reason: string;
  audit_seq: number | null;
}

export interface UserSummary {
  user_id: string;
  memories: number; // current: active, unconfirmed, quarantined or conflicted
  pending: number; // of those, waiting for a confirm or reject
  last_activity: string;
}

/** One version of one source to import: a thread (messages, each with a stable id) or a document. */
export interface ImportSource {
  sourceId: string; // opaque: never an email address or a title
  kind: string; // gmail, notion, drive, file, ...
  version: string; // the source's own version; the same version again is skipped
  messages?: Message[];
  document?: string;
  observedAt?: Date | string;
}

export interface ImportResult {
  import_id: string;
  status: "imported" | "unchanged" | "nothing_new";
  new_messages: number;
  /** Skipped: imported for this user before the user was forgotten. */
  forgotten_messages: number;
  result: AddResult | null;
}

export interface ImportRecord {
  id: string;
  user_id: string;
  source_id: string;
  kind: string;
  version: string;
  message_ids: string[];
  facts_extracted: number;
  imported_at: string;
  reverted_at: string | null;
}

// --- Documents and connectors -------------------------------------------------------

export interface IngestResult {
  document_id: string;
  version_id: string;
  version: number;
  status: "added" | "new_version" | "unchanged" | string;
  chunks: number;
  chunks_quarantined: number;
  facts: AddResult | null;
  facts_flagged: number;
  facts_reverted: number;
  chunks_pending: number;
}

export interface DocumentSummary {
  id: string;
  user_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  source_type: string;
  external_id: string | null;
  title: string | null;
  trust: Trust | string;
  status: string;
  created_at: string;
  updated_at: string;
  expires_at: string | null;
  version_id: string | null;
  version: number | null;
  mime_type: string | null;
  byte_size: number | null;
  chunks: number;
  chunks_quarantined: number;
  facts_learned: number;
}

export interface DocumentVersion {
  id: string;
  version: number;
  status: string;
  mime_type: string | null;
  byte_size: number | null;
  extractor: string;
  created_at: string;
  facts_learned: number;
}

/** A chunk's place in a version: ids and offsets, never its text. */
export interface ChunkSpan {
  id: string;
  version_id: string;
  ordinal: number;
  char_start: number;
  char_end: number;
  status: string;
}

export interface DocumentDetail {
  id: string;
  source_type: string;
  title: string | null;
  trust: Trust | string;
  status: string;
  versions: DocumentVersion[];
  chunks: ChunkSpan[];
  audit: AuditEntry[];
}

/** What deleting a document undid. audit_seq and chain_head anchor verifyAudit. */
export interface DeleteReceipt {
  document_id: string;
  revert_id: string;
  dry_run: boolean;
  chunks_removed: number;
  memories_reverted: string[];
  memories_restored: string[];
  memories_kept: string[];
  audit_seq: number | null;
  chain_head: string | null;
}

/** An outside program that pushes documents. The server keeps no credentials. */
export interface Connector {
  id: string;
  type: string;
  name: string;
  user_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  status: "active" | "paused" | "disconnected" | string;
  created_by: string;
  created_at: string;
  last_sync_at: string | null;
  last_sync: Record<string, unknown> | null;
  documents: Record<string, number>;
}

/** What disconnecting a connector did. audit_seq and chain_head anchor verifyAudit. */
export interface ConnectorReceipt {
  receipt_id: string;
  connector_id: string;
  forget: boolean;
  dry_run: boolean;
  reason: string;
  documents_forgotten: number;
  chunks_forgotten: number;
  memories_reverted: string[];
  memories_forgotten: string[];
  memories_restored: string[];
  memories_kept: string[];
  disconnected_at: string;
  audit_seq: number | null;
  chain_head: string | null;
}

/** One sync run, as counts: nothing a connector read reaches the audit log. */
export interface SyncRun {
  startedAt: string | Date;
  finishedAt: string | Date;
  added?: number;
  updated?: number;
  deleted?: number;
  skipped?: number;
  failed?: number;
}

/** A file to upload as a document. */
export interface DocumentFile {
  data: Blob | Uint8Array | ArrayBuffer;
  filename: string;
  /** Defaults to the Blob's type, else what the server guesses from the name. */
  contentType?: string;
}

export interface DocumentOptions extends Scope {
  title?: string;
  /** The source's own id (a URL, a file id): a re-send becomes a new version. */
  externalId?: string;
  metadata?: Record<string, unknown>;
  /** Defaults to "external": facts are held unconfirmed. */
  trust?: Trust;
  expiresAt?: string | Date;
  connectorId?: string;
  /** false: store and index only. Default true. */
  extractFacts?: boolean;
  actor?: string;
}

export interface UserList {
  users: UserSummary[];
  truncated: boolean;
  /** Pass as `cursor` for the next page; null at the end. */
  next_cursor?: string | null;
}

/** A page of a list endpoint: a plain array, plus the cursor for the next page (from
 *  the server's X-Next-Cursor header), null at the end. */
export type Page<T> = T[] & { nextCursor: string | null };

export interface Profile {
  user_id: string;
  version: number;
  lines: { text: string; memory_ids: string[]; stale: boolean; sensitivity?: Sensitivity[] }[];
  model: string;
  prompt_version: string;
  memories_read: number;
  created_at: string;
}

// --- Inputs ---------------------------------------------------------------------

export interface Message {
  role: string; // "user", "assistant", "tool", or a speaker's name
  content: string;
  id?: string;
  timestamp?: string;
  /** Where the text came from if the role doesn't say: "external" for tool output or documents. */
  source?: "user" | "agent" | "external";
}

export interface Fact {
  text: string;
  confidence: number;
  source_message_id: string;
  kind?: string;
  metadata?: Record<string, unknown>;
  status?: "active" | "unconfirmed";
  expires_at?: string;
  entities?: string[];
  source_excerpt?: string;
  extra?: Record<string, unknown>;
  trust?: "user" | "agent" | "external" | "app";
  /** false: stored as NEW and never compared with other memories (e.g. call summaries). */
  reconcile?: boolean;
  /** "replace": a contradiction supersedes the old fact even at equal confidence. */
  on_contradiction?: "confidence" | "replace";
}

export interface Scope {
  userId?: string;
  agentId?: string;
  sessionId?: string;
}

export interface Filters extends Scope {
  k?: number;
  includeHistory?: boolean;
  includeUnconfirmed?: boolean;
  includeQuarantined?: boolean;
  kinds?: string[];
  openItemsOnly?: boolean;
  metadata?: Record<string, unknown>;
  /**
   * Conditions on metadata keys: eq, ne, gt, gte, lt, lte, in, nin, contains, icontains,
   * exists, combined with and/or/not; a dotted key reaches into objects. E.g.
   * `{ priority: { gte: 2 }, or: [{ status: "open" }, { due_at: { lt: "2027-01-01" } }] }`.
   */
  where?: Record<string, unknown>;
  trust?: Trust[];
  /** Only memories labelled with any of these sensitive-data categories. */
  sensitivity?: Sensitivity[];
  /** Leave out memories labelled with any of these, e.g. ["health"]. */
  excludeSensitivity?: Sensitivity[];
  /** What was believed at this moment (ISO 8601 or Date). */
  asOf?: string | Date;
  /** What was true at this moment, by when facts were said (for imported history). */
  validAt?: string | Date;
  /** Only this project's memories (e.g. "github.com/owner/repo") and those in no project. */
  project?: string;
}

export interface SearchOptions extends Filters {
  /** Also return this many of the closest stored conversation turns. */
  turnsK?: number;
  /** Also return this many of the closest document chunks (in result.chunks). */
  chunksK?: number;
  /** Limit what comes back, e.g. ["chunks"]. */
  includeSources?: ("memories" | "turns" | "chunks")[];
}

export interface ListOptions extends Filters {
  orderBy?: "created_at" | "due_at";
}

export interface RevertCriteria {
  sourceMessageIds?: string[];
  sessionId?: string;
  since?: string | Date;
  until?: string | Date;
  trust?: Trust[];
  /** Undo what these documents taught. */
  documentIds?: string[];
}
