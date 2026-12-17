# Privacy for deployers

memory_layer stores what agents learn about people. This page is for whoever runs it
with real people's data: what it stores, where that data goes, how to answer requests,
and what it can't do for you.

**This is not legal advice.** memory_layer is a tool, not a compliance product, and it is
provided as is ([LICENSE](../LICENSE), sections 7 and 8). The references to the GDPR
and India's DPDP Act below are pointers to check with someone qualified, not
conclusions. Laws, and the terms of the providers named here, change.

## Who is responsible for what

- **You** decide what memory_layer is used for and whose data goes in. Under the GDPR
  you are the *controller*; under the DPDP Act, the *data fiduciary*. The privacy
  notice, the lawful basis, answering requests and reporting breaches are yours.
- **Your LLM provider** (OpenRouter and whoever it routes to, Amazon Bedrock, or a
  model you host) receives what people said, to extract facts. A hosted provider is
  your *processor*: you need a contract with it that covers this (GDPR Art. 28; DPDP
  s.8(2)), and to name it in your notice.
- **Your hosting** (the machine, Postgres, Neo4j if used, backups) is a processor too,
  unless you run it yourself.
- **The memory_layer project and its author** receive nothing. memory_layer is self-hosted
  and sends nothing home: no telemetry or analytics.

## What memory_layer stores

Everything is in your Postgres (and in Neo4j, if `MEMORY_LAYER_GRAPH_ENABLED`). Rows are
grouped by a scope: a `user_id`, and optionally an agent and a session.

| What | Holds | What forget does | Export includes it |
| --- | --- | --- | --- |
| Memories (`memories`) | Facts about the person, every version, their entities, embeddings, metadata, sensitive-data labels | Tombstone: text, entities, embedding, metadata, labels erased; id, scope and times stay | Yes |
| Provenance (`provenance`) | Which message each memory came from, a quoted excerpt, the comparison's reason | Excerpt, reason and extra fields erased | Yes |
| Turns (`turns`) | The messages each add was given (unless `MEMORY_LAYER_KEEP_TURNS=false`) | Text, embedding, role (a speaker's name) and when it was said erased; ids stay | Yes |
| Documents (`documents`, versions, chunks) | Text the app sent or a connector pushed, split into chunks | Tombstones: no title, external id, metadata, text, headings, hash or embedding | Yes |
| Profiles (`profiles`) | A short summary card built from the memories | Deleted | Yes |
| Imports (`imports`) | Which source versions were imported (email thread ids, versions) | Deleted; a hash of each imported message id is kept so a re-import can't bring it back | Yes |
| Connectors (`connectors`) | A label, the type, the last sync's counts | Disconnected, renamed "forgotten", counts erased | Yes |
| Jobs (`jobs`) | A queued request (and a file's bytes) until it runs | Queued ones cancelled; every job's input cleared | No: cleared when each job ends |
| Retry answers (`idempotent_requests`) | An add's answer (ids, not text), for 24 hours | Deleted | No |
| Audit log (`audit_log`) | Who did what, when: ids, numbers, actors, the reasons callers give. Never content | Nothing: it is append-only. A `FORGET` entry is added | Yes, the user's entries |
| Graph (Neo4j, optional) | Entity names and which memories mention them | The user's nodes and links deleted | No |
| API keys (`api_keys`) | Names, hashes of secrets, prefixes. No end-user data | Untouched | No |

The [export](how-it-works.md#exporting-what-is-stored-about-a-user)
(`GET /scopes/{user_id}/export`) lists every row in the "Yes" rows above.

**Logs** (stderr) name routes, not user ids. Log lines that must refer to a user use a
short hash ([Logs and metrics](operations.md#logs-and-metrics)). Your TLS proxy keeps
its own access log, with full paths, and those paths contain user ids: configure its
retention too.

## Where data goes

```mermaid
flowchart LR
    app[Your app / agent] -->|messages, documents| api[memory_layer API]
    api --> pg[(Postgres)]
    api -.->|optional| neo[(Neo4j)]
    api -->|"messages and chunks (screened), facts,<br/>the memories they're compared with"| llm[LLM provider]
    hf[Hugging Face Hub] -->|model files, once| api
```

- **To the LLM provider:** the text of each add's messages and of documents being
  learned from, the facts extracted, the stored memories each new fact is compared
  with, and, for profiles and reflection, the user's memories. Card, Aadhaar and PAN
  numbers are cut out before anything is sent. Health details are only labelled by
  default; with `MEMORY_LAYER_SENSITIVE_DATA__HEALTH=block`, a message that mentions one
  isn't sent at all. Searches don't call the LLM.
- **Embedding and reranking** run on your machine. The model files come from the
  Hugging Face Hub, and the library may ask the Hub whether they changed when a model
  loads; nothing about your users is sent. Set `HF_HUB_OFFLINE=1` once the files are
  downloaded to stop those requests.
- **Nothing else leaves:** no telemetry, analytics or error reporting.

## Settings for real people's data

Before the first real conversation goes in:

1. **An LLM provider with terms that fit.** Production mode
   (`MEMORY_LAYER_ENVIRONMENT=production`) refuses free OpenRouter models, which may log
   or train on prompts. Pick one of:
   - Amazon Bedrock in a region you choose (`MEMORY_LAYER_LLM_PROVIDER=bedrock`), under
     your AWS agreement. Bedrock states it doesn't store or train on prompts; check
     the current terms.
   - A model you host (Ollama, vLLM): nothing leaves your network.
   - OpenRouter with a paid model. In production memory_layer asks OpenRouter to route
     only to providers that don't keep or train on prompts
     (`MEMORY_LAYER_OPENROUTER_DATA_COLLECTION=deny`). Check which provider serves your
     model, where, and what its terms say.
2. **Health data.** It's a special category (GDPR Art. 9). The default labels it, so
   searches can leave it out (`exclude_sensitivity`), but it still reaches the LLM.
   Set `MEMORY_LAYER_SENSITIVE_DATA__HEALTH=block` to withhold such messages, or use a
   model you host. Detection is a word list: it misses things. See
   [Sensitive data](safety.md#sensitive-data-cards-aadhaar-pan-health).
3. **Opaque user ids.** Use an id from your own system that says nothing by itself
   (`acme:u_7f3a`, or an HMAC of your internal id), never a name, email or phone
   number. A forgotten user's id stays in the audit log, the forget ledger and your
   backups.
4. **Retention.** Set the periods your notice will promise:
   `MEMORY_LAYER_RETENTION_IDLE_DAYS`, `MEMORY_LAYER_RETENTION_SESSION_DAYS`,
   `MEMORY_LAYER_RETENTION_TURN_DAYS`, or `MEMORY_LAYER_KEEP_TURNS=false` to keep no
   messages at all ([Expiry and retention](operations.md#expiry-and-retention)).
5. **Keys with the least access.** Agent keys with a user-id prefix; `read` keys for
   dashboards; `erase` only on the key that handles deletion requests; a trust ceiling
   on keys that relay email or tool output; an expiry on each ([API keys](api.md)).
6. **Backups** kept for a fixed period (30 days is a common choice), encrypted, and
   restored only with the forget replay step ([Restoring](operations.md#restoring)).
7. **Children.** memory_layer can't tell how old anyone is. If children may use your
   agent, you need consent from a parent or guardian before their data goes in (DPDP
   s.9; GDPR Art. 8).

## Answering requests

| Request | How |
| --- | --- |
| Access, a copy (GDPR Art. 15 and 20; DPDP s.11) | `GET /scopes/{user_id}/export?reason=<ticket>` with an admin key: every stored row as JSON Lines, audited as `EXPORT`. Sensitive values that were cut out stay cut out. |
| Erasure of one thing ("forget my diagnosis") | `POST /memories/{id}/forget` with `{"reason": "<ticket>"}` (an `erase` key): the memory, its versions, what reflection drew from it and the messages it came from. Keep the receipt. ([Forgetting one memory](how-it-works.md#forgetting-one-memory)) |
| Erasure of an anonymous session (a chat or call before the person was identified) | `POST /sessions/{session_id}/forget` with `{"reason": "<ticket>"}` (an admin key): what the session stored with no user id. Rows with a user id go with that user's forget. |
| Erasure (GDPR Art. 17; DPDP s.12) | `POST /scopes/{user_id}/forget` with `{"reason": "<ticket>"}`. Keep the receipt. `GET /audit/verify?anchor_seq=…&anchor_hash=…` with its `audit_seq` and `chain_head` later shows the log still holds it. |
| Correction (GDPR Art. 16; DPDP s.12) | Add the right fact. When the comparison sees it contradicts the wrong one as an update, the new one replaces it and the old one is kept as history; otherwise both are marked conflicted for you to settle (`POST /memories/{id}/confirm`). To remove what a source taught, `POST /scopes/{user_id}/revert`. To erase the old wording, `POST /memories/{id}/forget` on that version with `"versions": "this"`. |
| Stop using data from a source | Disconnect the connector, with `forget` to also undo what it taught ([Connectors](integrations.md#connectors)). |

Do each within the deadline your law sets, and tell the person what was done.

## What forget doesn't reach

A receipt covers memory_layer's own tables (and Neo4j). It doesn't reach:

- **Backups** taken before the forget. They age out with your backup retention. If you
  restore one, forget again from the ledger
  ([Restoring](operations.md#restoring)).
- **Your LLM provider.** What it was sent stays under its own retention terms.
- **Copies elsewhere:** what your agent put in its own context, logs or replies; your
  app's database; your proxy's access logs; anything an export was given to.
- **The audit log.** It keeps the user id, the actor and the reasons callers gave, by
  design: the log can't be edited without breaking its hash chain. Hence opaque ids,
  and reasons that are ticket numbers.
- **Rows not under a user id.** Memories, turns and documents stored with only an
  agent or session id are not found by a user's forget. Forget a session's with
  `POST /sessions/{session_id}/forget` (admin keys). Rows stored with only an agent id
  and no session have no forget of their own.
- **A scope id** (agent and session ids) on tombstones.

## Templates

Starting points to adapt. Fill in the brackets.

### Sub-processor register

| Processor | What it receives | Where | Keeps it for | Trains on it | Contract |
| --- | --- | --- | --- | --- | --- |
| [LLM provider, e.g. Amazon Bedrock] | Messages, document text, facts, memories (screened) | [region] | [per its terms] | [no / yes] | [DPA link] |
| [Host of the API and Postgres] | Everything memory_layer stores | [region] | [your retention] | No | [DPA link] |
| [Backup storage] | Database backups | [region] | [e.g. 30 days] | No | [DPA link] |
| [Neo4j host, if used] | Entity names, memory links | [region] | Until forgotten | No | [DPA link] |
| [Your agent's model vendor] | What your agent sends it, including memories it recalls | [region] | [per its terms] | [no / yes] | [DPA link] |

Not processors: the Hugging Face Hub (model downloads only) and the memory_layer
project.

### Privacy notice paragraph

> [Product] remembers things you tell it, such as preferences and details about
> requests, so it doesn't ask again. It keeps each fact with where it came from. To
> read what you say and pick out those facts, we send your messages to [LLM provider]
> in [country]; it [does not keep them / keeps them for N days] and doesn't use them
> to train its models. [Card and ID numbers are removed first.] We keep what it
> remembers [until you ask us to delete it / for N months after it was last used].
> You can ask for a copy of what we hold about you, ask us to correct it, or ask us
> to delete it, at [contact]. Deleted data leaves our backups within [N] days.

### Risk assessment starter

A memory layer builds up a picture of each person over time, which may call for a
data protection impact assessment (GDPR Art. 35). Questions to answer:

- What will the agent remember, and is all of it needed for its purpose?
- Can special-category data (health, beliefs, sexuality) come up in conversation?
  What do you do with it: block, label and exclude, or keep?
- Can children use it?
- Who can read memories: which keys, prefixes and access levels? Who has admin keys?
- Which LLM provider, in which country, under which terms?
- How long is each kind of data kept, and what enforces it?
- How are access, correction and erasure requests handled, and by whom, within what
  time?
- What happens if a key leaks, or the database is copied? (The
  [threat model](threat-model.md) covers poisoning; your own covers the rest.)
- Could a memory be wrong, and what harm follows if the agent acts on it? How does a
  person see and correct it?

### Breach and deletion runbook

1. **Contain.** Revoke the leaked key (`python -m memory_layer.keys revoke <id>`). Every
   audit entry it caused names it as the actor: `GET /audit/entries?user_id=…` for a
   user it could reach, or `SELECT * FROM audit_log WHERE actor LIKE '<key name>%'` in
   the database. Change database passwords if the database was reached.
2. **Preserve evidence.** Run `GET /audit/verify` and keep the report. Take a backup
   before changing anything.
3. **Assess.** Whose data, which kinds, and whether it reached the LLM provider or left
   your systems.
4. **Notify, on time.** Under the GDPR, the supervisory authority within 72 hours of
   becoming aware (Art. 33), and the people affected if the risk is high (Art. 34).
   Under the DPDP Act, the Data Protection Board and each affected person (s.8(6)); the
   DPDP Rules set what to report and when. Check the current requirements.
5. **Erase where asked.** Forget, store each receipt with the request (in your ticket
   system, not in memory_layer), and note when backups holding the data expire.

## Connectors and Google data

The Gmail and Drive connectors read with Google's restricted scopes. Google's API
Services User Data Policy (Limited Use) limits passing that data to third parties and
using it to train AI models. Send it only to an LLM provider whose terms allow it, and
read the policy before you rely on it. Use an OAuth client of your own (an "Internal"
one in Google Workspace if you can). Publishing a shared client to others needs
Google's verification and a security assessment. The web connector stores pages it
fetches: you need the right to crawl and keep them.
