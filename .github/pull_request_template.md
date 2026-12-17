## What and why

## How it was checked

- [ ] `make check` passes (`make check-ci` if you touched the database or graph)
- [ ] `make check-clients` if a client changed; `make security` if dependencies changed
- [ ] New behaviour has a test that failed before the change
- [ ] Docs and `.env.example` updated if an endpoint or setting changed
- [ ] A new migration is a new numbered file (shipped ones are never edited)
