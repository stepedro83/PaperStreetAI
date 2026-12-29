---
title: "Architecture & Security Model"
type: concept
status: active
tags: [docs, architecture, security, mcp, hardening]
---

# Architecture & Security Model

Related: [[concepts/getting-started|Getting Started]] · [[concepts/integrations-cookbook|Integrations Cookbook]] · [[concepts/extending-and-plugins|Extending & Plugins]] · [[entities/demo-household|Demo Household]]

## Defense-in-Depth Layers

1. **Kernel-Level Read-Only Message Store (`:ro`)**
   - Only the dedicated Go `whatsapp-bridge` container mounts the SQLite store read-write.
   - `event-watcher`, `cron`, `telegram-bridge`, and `dashboard` mount it strictly `:ro`.
2. **Per-Container `tmpfs` MCP Isolation**
   - Each agent container renders its own `mcp_config.json` on an isolated `tmpfs` mount.
   - Untrusted-input workers (`cron`, `event-watcher`) never receive privileged MCP tools (smart home control, browser CDP, financial APIs, or outbound WhatsApp send).
   - Trusted interactive `/ai` commands detected by `event-watcher` are delegated over an authenticated internal API (`POST /api/internal/wa-ai`) to `dashboard`, keeping both `event-watcher` and `cron` strictly isolated.
3. **Pre-LLM Prompt-Injection Sanitization (`scripts/sanitize.py`)**
   - Strips zero-width and bidirectional Unicode obfuscation.
   - Flags suspicious instruction-override phrases.
   - Wraps untrusted content in randomized XML boundaries before passing it to the LLM.
4. **Forced Outbound AI Identity (Go Bridge Layer)**
   - When optional outbound WhatsApp replies are enabled (`WA_ENABLE_SEND=true`), `ensureAIPrefix()` in `whatsapp-bridge/main.go` idempotently enforces `🤖 [AI Assistant]:` on every outbound message and writes an audit line.
5. **Isolated Telegram User MTProto Session**
   - When the optional DM-only `telegram-user-bridge` profile is enabled, its `session.session` file lives in `TG_USER_SESSION_DIR=/app/session` mounted **solely** inside `telegram-user-bridge` — never exposed to `dashboard`, `cron`, `telegram-bridge`, or `event-watcher` (which only mount the SQLite DM store `:ro`).
6. **Zero-`env_file` Worker Isolation**
   - Untrusted-input workers (`cron`, `event-watcher`) inherit from `x-paperstreet-worker` with **no** `env_file: .env`, keeping `HA_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TG_API_HASH`, and `SEND_CONFIRM_SECRET` out of worker environments.
   - `scripts/llm_runner.py` also supports `--strip-secrets` before invoking any LLM subprocess.
7. **1-Tap HMAC-SHA256 Telegram Send Confirmation**
   - When `TG_USER_TRUSTED_PEERS` / `WA_TRUSTED_JIDS` are left empty, `scripts/send_confirm.py` queues an inline `✅ Confirm send` / `❌ Cancel` button on your Telegram bot.
   - Only `telegram-bridge`, `telegram-user-bridge`, and `whatsapp-bridge` hold `SEND_CONFIRM_SECRET`; single-use HMAC tokens bind channel, recipient, message SHA-256, nonce, and TTL (`SEND_CONFIRM_TTL_MINUTES`, default `10`), alongside `AI_ANCHOR_WINDOW_MINUTES` (default `30`).
8. **Zero-Token-First Design**
   - Deterministic tasks never call an LLM: local Tesseract OCR (`scripts/ocr_note.py`), Morning Briefing, expired-item pruning (`paperstreet-prune-urgent`), 2-way Web ↔ Telegram chat sync (`shared_chat.py`), nightly context auto-reset (preserves UI history while resetting `conversation_id`), and Git synchronization.
