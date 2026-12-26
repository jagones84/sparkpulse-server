# Contributing

- Branch from the default branch, keep changes focused, use Conventional
  Commits (`feat:`, `fix:`, `docs:`, `chore:`…).
- Run the smoke checks in CI locally (`python3 -m py_compile
  status_server.py`, start the server and curl `/status.json`).
- **No personal data in code or fixtures**: no real IPs/hostnames,
  usernames, tokens or absolute home paths. Configuration belongs in
  `config.env` (gitignored) — commit only `config.env.template`.
  History is scanned with gitleaks in CI.
