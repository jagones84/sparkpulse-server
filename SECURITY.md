# Security

This server has **no authentication** by design: it is meant to run on a
private network only (Tailscale or LAN) and serve your own phone.
**Never expose it to the public internet** (no port forwarding, no public
bind). Bind it with `SPARKPULSE_HOST` to a private address.

It reads system telemetry and proxies inference requests to your local
model router; it executes no shell commands from request input. The only
state-changing endpoint is `POST /api/commands` with
`{"action":"switch_model", ...}`.

Report vulnerabilities privately via GitHub Security Advisories
("Report a vulnerability" on the Security tab) instead of a public issue.
