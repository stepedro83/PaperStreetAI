# Security Policy

PaperStreetAI handles sensitive personal data (messages, emails, documents, smart-home controls). Security is a first-class architectural constraint, not an afterthought.

## Built-In Hardening Model

1. **Kernel-level read-only message store:** The WhatsApp SQLite database is mounted `:ro` into all agent, watcher, cron, and dashboard containers. Only the dedicated Go bridge holds read-write access.
2. **Per-container `tmpfs` MCP isolation:** Untrusted-input workers (`cron`, `event-watcher`) receive separate `mcp_config.json` files on `tmpfs` so privileged tools (smart home, browser CDP, financial APIs) are never reachable from automated ingestion.
3. **Prompt-injection sanitization:** External content passes through `scripts/sanitize.py` (strips bidi/zero-width Unicode tricks, flags injection patterns, wraps data in randomized XML delimiters) before reaching any LLM.
4. **Forced outbound AI identity:** When optional outbound messaging is enabled, the Go WhatsApp bridge idempotently enforces the `🤖 [AI Assistant]:` prefix at the transport layer so an LLM can never impersonate the owner.
5. **No exposed ports by default:** Services bind to loopback or an internal Docker network behind your reverse proxy + 2FA (e.g. Caddy + Authelia).

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities. Report privately via GitHub Security Advisories on this repository with:
- Affected component and version/commit
- Steps to reproduce
- Impact assessment

## Secrets Hygiene

Never commit `.env`, `state/`, OAuth credentials, SQLite databases, or real personal wiki notes. Run the secret/PII scan described in [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a pull request.
