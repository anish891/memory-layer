# Security policy

memory_layer stores what agents learn about people. It is designed so that what it
forgets is erased from its database and its audit log can't be quietly changed. A bug
that breaks either is a security bug.

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's private reporting instead: the
repository's **Security** tab → **Report a vulnerability**.

Include what you found, how to reproduce it, and which version or commit you tested.
You'll get an acknowledgement, a fix or a decision, and credit in the release notes
if you want it.

## Supported versions

| Version | Security fixes |
| --- | --- |
| 0.10.x (latest) | yes |
| older | no: upgrade |

## In scope

- **Authentication and key scoping:** using the API without a valid key, or an agent
  key reaching users outside its prefix, including through searches that name no user.
- **Erasure:** data about a forgotten user that survives `forget` in memories, turns,
  provenance, the entity graph, or search results.
- **The audit log:** changing or removing entries without `/audit/verify` noticing, or
  a forget receipt that verifies after the erasure was cut from the log.
- **Memory poisoning:** a way past the write policy's defences as
  [docs/threat-model.md](docs/threat-model.md) describes them. Examples: external text
  stored as the user's own words, a quarantined fact being searched or compared, or
  revert leaving a poisoned source's memories in place.
- **The inspector page and the clients:** script injection, path traversal in ids, or
  a client sending the API key somewhere other than its base URL.
- **Secrets:** the server logging or returning an API key, LLM key or AWS
  credential.

## Out of scope

- **Settings documented as insecure:** `MEMORY_LAYER_AUTH_REQUIRED=false`, and the dev
  passwords in docker-compose.yml (bound to 127.0.0.1).
- **Limits the threat model already states:** pattern rules can be paraphrased around,
  and a false fact with no instruction-like wording is stored like a true one. New
  bypass techniques are still welcome as ordinary issues.
- **Load beyond the per-key limits.** Rate limits are counted per API process, and
  failed logins aren't limited. Use a reverse proxy for anything stricter. A way to get
  past the per-key limits from a single process *is* in scope.
- **Vulnerabilities in dependencies** without a way to reach them through memory_layer.
  CI scans for these (osv-scanner, pip-audit, npm audit); updates are made by hand.

## How the project checks itself

Every push runs bandit, semgrep, gitleaks across the whole history, osv-scanner,
pip-audit, npm audit and zizmor (`make security` runs them locally). Accepted findings
are listed with a reason and a review date in [.security/README.md](.security/README.md).
