---
title: "Architecture & Security Model"
type: concept
status: active
tags: [docs, architecture, security, mcp, hardening]
---

# Architecture & Security Model

Related: [[concepts/getting-started|Getting Started]] · [[concepts/extending-and-plugins|Extending & Plugins]] · [[entities/demo-household|Demo Household]]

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
5. **Zero-Token-First Design**
   - Deterministic tasks never call an LLM: local Tesseract OCR (`scripts/ocr_note.py`), Morning Briefing, 2-way Web ↔ Telegram chat sync (`shared_chat.py`), nightly context auto-reset (preserves UI history while resetting `conversation_id`), and Git synchronization.
