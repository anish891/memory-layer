# Security scan exceptions

CI's `security` job (.github/workflows/ci.yml) fails on any finding not listed here.
Every exception has a reason and a review date. On that date, fix it, or re-justify it
and move the date. There are no blanket ignores.

It runs on every push and pull request, and every Monday on `main`, as does the
`docker-image` job (trivy, in image.yml; on pull requests only when they change what
goes into the image), so an advisory published against a dependency or base image that
hasn't changed fails a run within a week. GitHub emails the failure to whoever last
edited the schedule. To run them now: Actions, CI or Image, Run workflow (or
`make security` and `make image` locally). GitHub stops scheduled runs in a public
repository after 60 days without activity; re-enable them on the Actions tab.

| Tool | Scope | Rule / advisory | Why it's not a finding here | Review by |
| --- | --- | --- | --- | --- |
| gitleaks | `scripts/smoke_image.sh` in commit 4827f1c (`.gitleaksignore`) | `curl-auth-header` | A made-up key (`mr_nope_nope`) the image smoke test sends to check it gets 401. It never was a key. Later commits build it at run time instead. | 2027-12-13 |
| semgrep | whole repo | `python.sqlalchemy.security.sqlalchemy-execute-raw-query` | SQLAlchemy rule; this project uses psycopg 3, and every dynamic query is built with `psycopg.sql` (`SQL`, `Identifier`, `Placeholder`). bandit B608 and pyright's `LiteralString` query typing cover string-built SQL. | 2027-06-01 |
| semgrep | whole repo | `python.lang.compatibility.python37.python37-compatibility-importlib2` | Flags `importlib.resources` for Python 3.7; the server requires Python 3.12 (pyproject.toml `requires-python`). | 2027-06-01 |
| trivy (image; CI `docker-image` job, `make image`) | API image OS packages | HIGH rows with no Debian fix yet (47 on 2026-12-08: util-linux tools such as mount and login, libsqlite3, ncurses, systemd libs) | Nothing to upgrade to. The app runs as uid 10001, never calls mount or login, and doesn't use sqlite. The Dockerfile's `apt-get upgrade` picks fixes up on the next build. | 2027-03-01 |

Dependency advisories accepted as risks go in `osv-scanner.toml` (id, reason,
`ignoreUntil`). It's currently empty: no known vulnerability in uv.lock or
clients/typescript/package-lock.json as of 2026-12-05.
