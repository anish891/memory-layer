// memory_layer inspector: a read-only view over the API.
// Memories can contain anything a user, a tool or an attacker wrote, so text is only
// ever inserted with textContent, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const state = { key: sessionStorage.getItem("mr_key") || "", user: "" };

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name === "class") node.className = value;
    else if (name === "onclick") {
      node.addEventListener("click", value);
      // A clickable that isn't a button (a list item holding block content) gets what a
      // button has: a place in the tab order, a role, and Enter and Space.
      if (tag !== "button") {
        node.setAttribute("role", "button");
        node.setAttribute("tabindex", "0");
        node.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            value(event);
          }
        });
      }
    }
    // Through the CSSOM, which the page's CSP allows; a style attribute it would block.
    else if (name === "width") node.style.width = value;
    else node.setAttribute(name, value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// Flex rows only space out elements, so loose strings get a span each.
const meta = (...items) =>
  el(
    "div",
    { class: "meta" },
    items.flat().map((x) => (x == null || x === false || x instanceof Node ? x : el("span", {}, x))),
  );
const chip = (text, cls = "") => el("span", { class: `chip ${cls || text}` }, text);
const when = (iso) => (iso ? new Date(iso).toLocaleString() : "");

// Errors stay until clicked (a 6-second toast was easy to miss).
function showError(message) {
  const box = $("error");
  box.textContent = `${message} (click to dismiss)`;
  box.hidden = false;
  box.onclick = () => (box.hidden = true);
}

// FastAPI's validation errors are a list: say which field and what is wrong with it.
function readable(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((d) => `${(d.loc || []).filter((part) => part !== "body").join(".") || "request"}: ${d.msg}`).join("; ");
  }
  return JSON.stringify(detail);
}

// Each panel draws only the answer to the newest request made for it: a slower,
// earlier answer must not replace a later one (two quick clicks, a new search).
const latest = {};
function ticket(slot) {
  const mine = (latest[slot] = (latest[slot] || 0) + 1);
  return () => latest[slot] === mine;
}

async function api(method, path, body) {
  const headers = { "content-type": "application/json" };
  if (state.key) headers.authorization = `Bearer ${state.key}`;
  const response = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      detail = readable((await response.json()).detail);
    } catch (_) {}
    const error = new Error(`${response.status}: ${detail}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

// --- memories -------------------------------------------------------------------

async function loadMemories(event) {
  if (event) event.preventDefault();
  const query = $("query").value.trim();
  const asOf = $("asof").value;
  const body = {
    user_id: state.user,
    k: 100,
    include_history: $("history").checked,
    include_quarantined: $("quarantined").checked,
    include_unconfirmed: $("unconfirmed").checked,
  };
  if (query) body.query = query;
  if (asOf) body.as_of = new Date(asOf).toISOString();
  if (query && $("chunks").checked) body.chunks_k = 5;
  const current = ticket("list");
  try {
    const result = await api("POST", "/memories/search", body);
    if (!current()) return;
    renderList(result);
  } catch (error) {
    showError(error.message);
  }
}

function renderList(result) {
  const list = $("list");
  list.replaceChildren();
  // Said aloud once the list is drawn (A11Y-008).
  $("announce").textContent = `${result.hits.length} memor${result.hits.length === 1 ? "y" : "ies"}${(result.chunks || []).length ? ` and ${result.chunks.length} passages` : ""}`;
  const chunks = result.chunks || [];
  if (!result.hits.length && !chunks.length) {
    list.append(el("p", { class: "empty padded" }, "Nothing matches."));
    return;
  }
  if (chunks.length) list.append(el("h3", { class: "section-title" }, "Memories"));
  for (const hit of result.hits) {
    const m = hit.memory;
    const item = el(
      "div",
      { class: "item", onclick: () => selectMemory(m.id, item) },
      el("div", { class: "text" }, m.text ?? "(forgotten)"),
      meta(
        chip(m.status),
        chip(m.trust || "user", m.trust === "external" ? "external" : ""),
        m.kind !== "fact" ? chip(m.kind, "") : null,
        `conf ${m.confidence.toFixed(2)}`,
        `v${m.version}`,
        when(m.created_at),
      ),
      hit.breakdown ? bars(hit.breakdown, result.weights) : null,
    );
    list.append(item);
  }
  if (!chunks.length) return;
  // Passages are document text: external content, shown as text like everything else.
  list.append(el("h3", { class: "section-title" }, "Document passages"));
  for (const hit of chunks) {
    const c = hit.chunk;
    list.append(
      el(
        "div",
        { class: "item chunk", onclick: () => openDocument(c.document_id) },
        el("div", { class: "text" }, c.text ?? "(withheld)"),
        meta(
          chip(c.trust || "external", c.trust === "user" ? "" : "external"),
          c.title || "(untitled)",
          `v${c.version}`,
          c.heading,
          `chars ${c.char_start}–${c.char_end}`,
          `score ${hit.breakdown.score.toFixed(3)}`,
        ),
      ),
    );
  }
}

function bars(breakdown, weights) {
  const rows = ["cosine", "keyword", "entity", "recency", "confidence", "graph"]
    .filter((name) => name in breakdown && (weights[name] ?? 0) > 0)
    .flatMap((name) => [
      el("span", {}, name),
      el("span", { class: "bar" }, el("i", { width: `${Math.round(breakdown[name] * 100)}%` })),
      el("span", {}, breakdown[name].toFixed(2)),
    ]);
  return el("div", { class: "bars" }, ...rows, el("span", {}, "score"), el("span"), el("span", {}, breakdown.score.toFixed(3)));
}

async function selectMemory(id, item) {
  for (const node of document.querySelectorAll(".item.selected")) node.classList.remove("selected");
  if (item) item.classList.add("selected");
  const detail = $("detail");
  detail.replaceChildren(el("p", { class: "empty" }, "Loading…"));
  const current = ticket("detail");
  try {
    const [why, history] = await Promise.all([
      api("GET", `/memories/${encodeURIComponent(id)}/explain`),
      api("GET", `/memories/${encodeURIComponent(id)}/history`),
    ]);
    if (!current()) return;
    renderDetail(why, history);
  } catch (error) {
    if (current()) detail.replaceChildren(el("p", { class: "empty" }, error.message));
  }
}

function related(label, items) {
  if (!items || !items.length) return [];
  return [
    el("h3", {}, label),
    ...items.map((r) =>
      meta(chip(r.status), el("button", { type: "button", class: "link", onclick: () => selectMemory(r.id) }, r.text ?? "(forgotten)")),
    ),
  ];
}

function renderDetail(why, history) {
  const m = why.memory;
  const sources = why.sources.map((s) =>
    el(
      "div",
      {},
      meta(chip(s.relation || "source", ""), chip(s.trust || m.trust || "user", s.trust === "external" ? "external" : ""), el("span", { class: "mono" }, s.source_message_id), s.extractor_model, s.prompt_version, when(s.created_at)),
      s.source_excerpt ? el("div", { class: "quote" }, s.source_excerpt) : null,
      s.document
        ? meta(
            "learned from",
            el("button", { type: "button", class: "link", onclick: () => openDocument(s.document.document_id) }, s.document.title || "(untitled document)"),
            `version ${s.document.version}`,
            `characters ${s.document.char_start}–${s.document.char_end}`,
          )
        : null,
      s.relation_reason ? meta(`why: ${s.relation_reason}`) : null,
    ),
  );
  const ranking = why.last_ranking
    ? [el("h3", {}, "Last time it was returned"), meta(`rank ${why.last_ranking.rank} of ${why.last_ranking.k}`, when(why.last_ranking.at), `audit #${why.last_ranking.audit_seq}`), bars(why.last_ranking.breakdown, Object.fromEntries(Object.keys(why.last_ranking.breakdown).map((k) => [k, 1])))]
    : [];
  const audit = el(
    "table",
    {},
    el("tr", {}, el("th", {}, "#"), el("th", {}, "action"), el("th", {}, "actor"), el("th", {}, "reason"), el("th", {}, "when")),
    history.audit.map((e) => el("tr", {}, el("td", { class: "mono" }, e.seq), el("td", {}, e.action), el("td", {}, e.actor), el("td", {}, e.reason ?? ""), el("td", {}, when(e.created_at)))),
  );
  $("detail").replaceChildren(
    el("h3", {}, "Memory"),
    el("div", { class: "quote" }, m.text ?? "(forgotten)"),
    // replaceChildren writes null as text: absent parts are spread from an empty list.
    ...(m.source_changed_at
      ? [el("p", { class: "flag" }, `A newer version of its document no longer says this (noticed ${when(m.source_changed_at)}).`)]
      : []),
    meta(chip(m.status), chip(m.trust || "user"), `created by ${why.created_by ?? "?"}`, `conf ${m.confidence.toFixed(2)}`, m.valid_to ? `valid until ${when(m.valid_to)}` : "valid now", el("span", { class: "mono" }, m.id)),
    el("h3", {}, "Where it came from"),
    ...sources,
    ...related("Earlier version", why.previous_version ? [why.previous_version] : []),
    ...related("Later versions", why.next_versions),
    ...related("Conflicts with", why.conflicts),
    ...ranking,
    el("h3", {}, `Audit trail (${history.versions.length} version${history.versions.length === 1 ? "" : "s"})`),
    audit,
    ...(history.more_accesses ? [el("p", { class: "empty" }, `Only the newest searches that returned it are listed; it was returned ${history.versions.reduce((n, v) => n + v.access_count, 0)} times in all.`)] : []),
  );
}

// --- profile ----------------------------------------------------------------------

async function loadProfile() {
  const section = $("profile");
  const current = ticket("profile");
  try {
    const profile = await api("GET", `/scopes/${encodeURIComponent(state.user)}/profile`);
    if (!current()) return;
    section.replaceChildren(
      el(
        "div",
        { class: "card" },
        meta(`version ${profile.version}`, profile.model, profile.prompt_version, `${profile.memories_read} memories read`, when(profile.created_at)),
        el(
          "ul",
          {},
          profile.lines.map((line) =>
            el(
              "li",
              { class: line.stale ? "stale" : "" },
              line.text,
              " ",
              line.memory_ids.map((id, i) => el("button", { type: "button", class: "link mono", onclick: () => openMemory(id) }, `[${i + 1}]`)),
              line.stale ? el("span", { class: "chip reverted" }, "stale") : null,
            ),
          ),
        ),
        el("p", { class: "empty" }, "Struck-through lines cite a memory that is no longer current. Refreshing is a write, so it isn't offered here: POST /scopes/{user}/profile/refresh."),
      ),
    );
  } catch (error) {
    section.replaceChildren(el("p", { class: "empty" }, error.status === 404 ? "No profile yet." : error.message));
  }
}

function openMemory(id) {
  switchTab("memories");
  selectMemory(id);
}

// --- documents ----------------------------------------------------------------------

async function loadDocuments() {
  const list = $("doc-list");
  const forgotten = $("forgotten-docs").checked;
  const current = ticket("documents");
  try {
    const documents = await api("GET", `/documents?user_id=${encodeURIComponent(state.user)}&limit=500&include_forgotten=${forgotten}`);
    if (!current()) return;
    list.replaceChildren();
    if (!documents.length) {
      list.append(el("p", { class: "empty padded" }, "No documents."));
      return;
    }
    for (const d of documents) {
      const item = el(
        "div",
        { class: "item", "data-id": d.id, onclick: () => selectDocument(d.id) },
        el("div", { class: "text" }, d.title || "(untitled)"),
        meta(
          chip(d.status),
          chip(d.trust, d.trust === "external" ? "external" : ""),
          d.source_type,
          d.version ? `v${d.version}` : null,
          `${d.chunks} chunk${d.chunks === 1 ? "" : "s"}`,
          d.chunks_quarantined ? chip(`${d.chunks_quarantined} quarantined`, "quarantined") : null,
          `${d.facts_learned} fact${d.facts_learned === 1 ? "" : "s"} learned`,
          when(d.updated_at),
        ),
      );
      list.append(item);
    }
  } catch (error) {
    showError(error.message);
  }
}

async function selectDocument(id) {
  for (const node of document.querySelectorAll("#doc-list .item")) node.classList.toggle("selected", node.dataset.id === id);
  const detail = $("doc-detail");
  detail.replaceChildren(el("p", { class: "empty" }, "Loading…"));
  const current = ticket("document");
  try {
    const document_ = await api("GET", `/documents/${encodeURIComponent(id)}`);
    if (!current()) return;
    renderDocument(document_);
  } catch (error) {
    if (current()) detail.replaceChildren(el("p", { class: "empty" }, error.message));
  }
}

const SHOWN_CHUNKS = 200;

function renderDocument(d) {
  const versions = new Map(d.versions.map((v) => [v.id, v.version]));
  const versionTable = el(
    "table",
    {},
    el("tr", {}, el("th", {}, "version"), el("th", {}, "status"), el("th", {}, "type"), el("th", {}, "bytes"), el("th", {}, "extractor"), el("th", {}, "facts"), el("th", {}, "when")),
    d.versions.map((v) =>
      el("tr", {}, el("td", {}, v.version), el("td", {}, v.status), el("td", {}, v.mime_type ?? ""), el("td", {}, v.byte_size ?? ""), el("td", {}, v.extractor), el("td", {}, v.facts_learned), el("td", {}, when(v.created_at))),
    ),
  );
  const chunkTable = el(
    "table",
    {},
    el("tr", {}, el("th", {}, "#"), el("th", {}, "version"), el("th", {}, "characters"), el("th", {}, "status"), el("th", {}, "id")),
    d.chunks.slice(0, SHOWN_CHUNKS).map((c) =>
      el("tr", {}, el("td", {}, c.ordinal), el("td", {}, versions.get(c.version_id) ?? "?"), el("td", {}, `${c.char_start}–${c.char_end}`), el("td", {}, c.status), el("td", { class: "mono" }, c.id.slice(0, 8))),
    ),
  );
  const auditTable = el(
    "table",
    {},
    el("tr", {}, el("th", {}, "#"), el("th", {}, "action"), el("th", {}, "actor"), el("th", {}, "reason"), el("th", {}, "when")),
    d.audit.map((e) =>
      el("tr", {}, el("td", { class: "mono" }, el("button", { type: "button", class: "link", onclick: () => openAudit(e.seq) }, e.seq)), el("td", {}, e.action), el("td", {}, e.actor), el("td", {}, e.reason ?? ""), el("td", {}, when(e.created_at))),
    ),
  );
  $("doc-detail").replaceChildren(
    el("h3", {}, "Document"),
    el("div", { class: "quote" }, d.title || "(untitled)"),
    meta(chip(d.status), chip(d.trust, d.trust === "external" ? "external" : ""), d.source_type, el("span", { class: "mono" }, d.id)),
    el("h3", {}, `Versions (${d.versions.length})`),
    versionTable,
    el("h3", {}, `Chunks (${d.chunks.length}): offsets only, the API never lists their text`),
    chunkTable,
    ...(d.chunks.length > SHOWN_CHUNKS ? [el("p", { class: "empty" }, `First ${SHOWN_CHUNKS} shown.`)] : []),
    el("h3", {}, "Audit entries"),
    d.audit.length ? auditTable : el("p", { class: "empty" }, "None."),
  );
}

async function openDocument(id) {
  switchTab("documents", false);
  await loadDocuments();
  selectDocument(id);
}

// --- connectors ---------------------------------------------------------------------

async function loadConnectors() {
  const section = $("connectors");
  const current = ticket("connectors");
  try {
    const connectors = await api("GET", `/connectors?user_id=${encodeURIComponent(state.user)}&include_disconnected=true&limit=500`);
    if (!current()) return;
    if (!connectors.length) {
      section.replaceChildren(el("p", { class: "empty" }, "No connectors. A connector runs outside memory_layer and pushes documents; the server keeps no credentials."));
      return;
    }
    const counts = (record) =>
      Object.entries(record || {})
        .filter(([, value]) => typeof value === "number")
        .map(([name, value]) => `${value} ${name}`);
    section.replaceChildren(
      el(
        "div",
        { class: "cards" },
        connectors.map((c) =>
          el(
            "div",
            { class: "card" },
            el("h3", {}, c.name),
            meta(chip(c.status, c.status === "active" ? "active" : c.status === "paused" ? "unconfirmed" : "reverted"), c.type, `by ${c.created_by}`, when(c.created_at)),
            meta("documents:", counts(c.documents).join(", ") || "none"),
            c.last_sync_at ? meta(`last sync ${when(c.last_sync_at)}:`, counts(c.last_sync).join(", ")) : meta("never synced"),
            el("div", { class: "meta mono" }, c.id),
          ),
        ),
      ),
      el("p", { class: "empty" }, "Pausing, resuming and disconnecting are writes, so they aren't offered here."),
    );
  } catch (error) {
    section.replaceChildren(el("p", { class: "empty" }, error.message));
  }
}

// --- audit ------------------------------------------------------------------------

async function loadAudit() {
  const current = ticket("audit");
  try {
    const entries = await api("GET", `/audit/entries?user_id=${encodeURIComponent(state.user)}&limit=500`);
    if (!current()) return;
    $("entries").replaceChildren(
      el(
        "table",
        {},
        el("tr", {}, el("th", {}, "#"), el("th", {}, "action"), el("th", {}, "actor"), el("th", {}, "memory"), el("th", {}, "reason"), el("th", {}, "when"), el("th", {}, "hash")),
        entries.map((e) =>
          el(
            "tr",
            { id: `audit-${e.seq}` },
            el("td", { class: "mono" }, e.seq),
            el("td", {}, e.action),
            el("td", {}, e.actor),
            el("td", { class: "mono" }, e.memory_id ? el("button", { type: "button", class: "link", onclick: () => openMemory(e.memory_id) }, e.memory_id.slice(0, 8)) : ""),
            el("td", {}, e.reason ?? ""),
            el("td", {}, when(e.created_at)),
            el("td", { class: "mono" }, e.hash.slice(0, 12)),
          ),
        ),
      ),
    );
  } catch (error) {
    showError(error.message);
  }
}

async function openAudit(seq) {
  switchTab("audit", false);
  await loadAudit();
  const row = $(`audit-${seq}`);
  if (!row) {
    showError(`Entry ${seq} isn't among this user's latest 500 entries.`);
    return;
  }
  for (const node of document.querySelectorAll("tr.highlight")) node.classList.remove("highlight");
  row.classList.add("highlight");
  row.scrollIntoView({ block: "center" });
}

async function verify() {
  const verdict = $("verdict");
  verdict.textContent = "Checking…";
  verdict.className = "";
  const current = ticket("verify");
  try {
    const report = await api("GET", "/audit/verify");
    if (!current()) return;
    verdict.textContent = report.ok
      ? `Intact: ${report.entries_checked} entries, head ${report.head_hash.slice(0, 16)}…`
      : `Broken at entry ${report.first_break.seq}: ${report.first_break.reason}`;
    verdict.className = report.ok ? "ok" : "bad";
  } catch (error) {
    verdict.textContent = error.message;
    verdict.className = "bad";
  }
}

// --- wiring -----------------------------------------------------------------------

function switchTab(name, load = true) {
  for (const button of document.querySelectorAll("#tabs button")) {
    const on = button.dataset.tab === name;
    button.classList.toggle("active", on);
    // Which view is showing, as the console's nav says it (A11Y-007).
    if (on) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const section of document.querySelectorAll(".tab")) section.hidden = section.id !== name;
  if (!load) return; // the caller loads it and then acts on what it loaded
  if (name === "documents") loadDocuments();
  if (name === "connectors") loadConnectors();
  if (name === "profile") loadProfile();
  if (name === "audit") loadAudit();
}

document.addEventListener("DOMContentLoaded", () => {
  $("key").value = state.key;
  $("connect").addEventListener("submit", (event) => {
    event.preventDefault();
    state.key = $("key").value.trim();
    state.user = $("user").value.trim();
    // Session storage only: the key is gone when the tab closes.
    sessionStorage.setItem("mr_key", state.key);
    $("tabs").hidden = false;
    switchTab("memories");
    loadMemories();
  });
  $("search").addEventListener("submit", loadMemories);
  $("verify").addEventListener("click", verify);
  $("forgotten-docs").addEventListener("change", loadDocuments);
  for (const button of document.querySelectorAll("#tabs button")) button.addEventListener("click", () => switchTab(button.dataset.tab));
});
