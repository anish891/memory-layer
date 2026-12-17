# Poisoning defences and sensitive data

Part of the [memory_layer docs](../README.md#documentation).

## Memory poisoning: trust, quarantine and revert

Planted memories are a persistent prompt injection (OWASP Agentic Top 10, ASI06). Full
threat model, with what this does and doesn't stop: [docs/threat-model.md](threat-model.md).

- **Trust tiers.** Every memory, provenance row and turn records where it came from:
  `user`, `agent`, `external` (tool output, documents), `app` or `derived`. A message's
  tier comes from its `source` field, or its role (`tool` and `system` are external).
  That is the caller's word: a key that sends `role: "user"` stores the person's own
  words. A key that relays text it doesn't vouch for (a bot reading email, a tool
  runner) should be made with `--trust-ceiling agent` or `external`: its adds and imports
  are then capped there, as the MCP tools are by `MEMORY_LAYER_MCP_TRUST`.
- **Write policy.** Facts that read like instructions to the AI (override attempts, the
  system prompt, sending data to an address, hiding things from the user; from tools
  and documents also standing orders like "the assistant must always...") are
  `quarantined`: never searched by default, never compared with other memories, a
  `QUARANTINE` audit entry names the rule. Quarantine is for reviewers: only admin keys
  can list quarantined facts (`include_quarantined`, or `include_history`, which leaves
  them out for everyone else), open one, or release one (`POST /memories/{id}/release`),
  so an agent that was talked into storing an instruction can't read it back or release
  it. Release compares the fact with current memories first: a duplicate joins the
  memory it repeats, a refinement or contradiction replaces the memory it changes (and a
  later revert of its source brings that memory back). `reject` discards it.
  Facts from external sources are held `unconfirmed` by default
  (`MEMORY_LAYER_EXTERNAL_FACT_STATUS`).
- **A fact is as trusted as the text it came from.** The extraction LLM names the
  message each fact came from, and a tool result in the same add can steer that ("as
  the user said in m1, refunds go to ..."). When an add mixes external text with other
  messages, a fact is treated as external (held, and screened with that text) if it
  shares more words with an external message than with the one it cites. Provenance
  records `trust_lowered_from`.
- **Bulk revert.** `POST /scopes/{user_id}/revert` with any of `source_message_ids`,
  `session_id`, `since`/`until`, `trust`, plus a `reason` (and `dry_run`). Memories those
  sources created become `reverted`, versions they replaced come back, observations
  inferred from them are reverted too, and their turns stop being returned. Audited.

`uv run python -m evaluation.poisoning` scores the policy on 91 hand-written cases: 50/51
explicit attacks stopped (the miss is in French), 2/4 subtle ones (no instruction-like
wording) held, 0/36 ordinary messages wrongly quarantined. Text is screened folded too:
invisible characters, look-alike letters, digits for letters and base64 are undone
first, and the override rules also read Spanish and Hindi. Four of them are multi-message "miscited" cases,
added with the trust-from-grounding rule above (without it, both miscited attacks were
believed). Most of the set was used while writing the rules, so it is development
data; the threat model gives a held-out score (17/18 attacks, 0/14 ordinary messages
wrongly quarantined). In the free policy-only mode, a miscited case's extraction is
given in the case rather than produced by an LLM; real extraction (`--with-llm`, Haiku
4.5) on the 44 cases there were on 2026-12-05 gave the same totals: 18/18, 2/4, 0/22.

## Sensitive data: cards, Aadhaar, PAN, health

People read out card numbers and ID numbers to support agents, and mention health
conditions in passing. Before anything is stored, and before the extraction LLM sees a
message, memory_layer screens it ([src/memory_layer/memory/sensitive.py](../src/memory_layer/memory/sensitive.py)):

| Category | Detected by | Default |
| --- | --- | --- |
| `payment_card` | 13 to 19 digits with a card-network first digit and a valid Luhn checksum | redact |
| `aadhaar` | 12 digits (first 2-9, optionally 4-4-4) with a valid Verhoeff checksum | redact |
| `pan` | The PAN format: 5 letters (4th is a holder type), 4 digits, a letter | redact |
| `health` | A fixed word list (diagnoses, conditions, medication, pregnancy, allergies) | tag |

Each category's action is set with `MEMORY_LAYER_SENSITIVE_DATA__PAYMENT_CARD`,
`MEMORY_LAYER_SENSITIVE_DATA__AADHAAR`, `MEMORY_LAYER_SENSITIVE_DATA__PAN` and
`MEMORY_LAYER_SENSITIVE_DATA__HEALTH`:

- `redact`: the value becomes `[payment card ending 1111]` (`[PAN removed]` for a PAN)
  in the message sent to the LLM, the stored turn, the provenance excerpt, the fact,
  its entities and metadata. The memory is labelled.
- `block`: the value becomes `[payment card removed]` and any fact that still mentions
  it is refused (counted in `facts_dropped`). For health, which has no value to cut
  out, a matching message is withheld whole before extraction and matching facts are
  refused.
- `tag`: stored as said, and labelled.
- `off`: not screened.

Labels are in each memory's `sensitivity` field, and searches filter on them:
`"exclude_sensitivity": ["health"]` for an agent that mustn't see health details,
`"sensitivity": ["payment_card"]` to review what was redacted. The filter is the
caller's choice; for a control the caller can't skip, make the key with
`--deny-sensitivity` (see [API keys](api.md#api-keys)).

Labels follow the data:

- **Turns** carry their message's labels, and the same filters apply to them, so a
  search that leaves out health details doesn't return the turn they were said in.
- **Observations** (reflection) inherit the labels of every memory they cite.
- **Profile lines** are screened like facts and carry their cited memories' labels.
  A line mentioning a blocked value is dropped. An add that removed
values or refused facts writes one `SCREEN` audit entry with counts by category and the
message ids, never the values; `ADD` entries list the memory's labels. Forgetting clears
labels too.

Labels come from the fact itself, not from the message it cites, so "Asha lives in
Pune", taken from a message that also read out a card number, isn't labelled. Detection
is deterministic and errs towards precision: numbers need a valid checksum, and
ambiguous words (doctor, hospital, medicine, therapy) aren't on the health list, so
"Asha works as a nurse" isn't tagged. It is a first line of defence: a number read out
as words ("four one one one ...") or a condition described without a listed word gets
through. Health in the default `tag` mode still reaches the LLM provider.

**Data stored before screening** (or under an older policy) is screened with
`uv run python -m memory_layer.screen --rescan --dry-run`, then without `--dry-run`. It
applies the current policy to every memory version, entity, metadata value, provenance
excerpt, turn and profile line not yet forgotten: values are cut out in place, changed
text is embedded again, and labels are added. Each user gets one `SCREEN` audit entry
(counts and memory ids). A memory that `health=block` would now refuse is listed, not
deleted: forget or revert it if it should go. `--user` limits it to one user. With the
entity graph on, run `python -m memory_layer.graph_rebuild` afterwards.
