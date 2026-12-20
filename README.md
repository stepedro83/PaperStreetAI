# PaperStreetAI

> **First rule of self-hosting: your private data never leaves Paper Street.**

**PaperStreetAI** is a **security-first, zero-token-first Personal AI Homelab & Compiled LLM Wiki** running in Docker Compose.

Instead of blindly stuffing raw emails, chats, and PDFs into a heavy vector database—or exposing an unguarded agent to prompt injections—PaperStreetAI compiles your incoming signals into a **plain, Git-versioned Markdown Knowledge Graph**, surrounded by **defense-in-depth container isolation** and **zero-token automation** wherever an LLM isn't needed.

---

## Why PaperStreetAI?

| Pillar | What it does |
|---|---|
| **Defense-in-Depth Security** | WhatsApp SQLite mounted `:ro` at the kernel level, per-container `tmpfs` MCP isolation, pre-LLM Unicode/injection sanitization with randomized untrusted XML boundaries, mandatory idempotent AI-assistant outbound prefix enforced in Go, zero exposed ports behind Caddy/Authelia. |
| **Zero-Token Where Possible** | Local **Tesseract OCR** (`ita+eng+deu+fra`), deterministic Morning Briefing, nightly **context auto-reset** (keeps UI history visible, clears model `conversation_id`), 2-way Web ↔ Telegram chat sync, and automatic Git sync — all at **0 LLM tokens**. |
| **Compiled LLM Wiki + Source Viewer** | Human-readable Markdown vault with `[[wikilinks]]`, interactive Canvas Knowledge Graph with golden RAG/search highlighting, and direct access to original sources (full read-only WhatsApp thread modal, Gmail deep-links, Google Drive links, Home Assistant entities). |
| **Pluggable LLM Runner** | Bring your own backend via `scripts/llm_runner.py`: `agy`, `claude`, `codex`, `ollama`, or any `openai-compat` endpoint. |
| **Zero-Bloat UI** | Single-file Python/HTML/JS dashboard + installable PWA (no React/Webpack build chain). Runs comfortably on a tiny mini-PC. |

---

## Architecture

```mermaid
flowchart LR
    subgraph Channels["User Channels"]
        Web["Web Dashboard / PWA"]
        TG["Telegram Bot"]
        Voice["Voice / Phone (optional)"]
    end

    subgraph Core["Hardened Core (agy-net)"]
        Dash["dashboard (Python + Canvas Graph)"]
        TGB["telegram-bridge (shared_chat + flock)"]
        EW["event-watcher (WA / Gmail / HA / Frigate)"]
        Cron["agy-cron (supercronic + quota cap)"]
        LLM["Pluggable LLM Runner"]
    end

    subgraph Data["Local Single Source of Truth"]
        Wiki["Git Markdown Wiki + RAG"]
        WA["whatsapp-bridge (:ro SQLite)"]
        OCR["Local Tesseract OCR (0 tokens)"]
    end

    Web <--> Dash
    TG <--> TGB
    Dash <-->|2-way sync, 0 tokens| TGB
    Dash --> Wiki
    Dash --> OCR
    EW -->|sanitize + tmpfs MCP| LLM
    Cron -->|0-token preflight| LLM
    WA -.->|:ro mount| EW
    WA -.->|:ro mount| Dash
    LLM --> Wiki
```

---

## Try the 30-Second Interactive Demo (Zero Credentials Needed)

Explore the live Dashboard, Knowledge Graph, golden search highlighting, Original Sources bar, and **complete self-documenting guides** inside `./demo-wiki/`:

```bash
git clone git@github.com:stepedro83/PaperStreetAI.git
cd PaperStreetAI
docker compose -f docker-compose.demo.yml up --build
```

Open **`http://127.0.0.1:8088`** and click the **Knowledge Base** tab. Everything you need to **use, operate, patch, extend, and contribute** to PaperStreetAI is right inside the interactive wiki graph!

---

## Quick Start (Full Homelab Stack)

1. Copy the environment template and secure it:
   ```bash
   cp .env.example .env && chmod 600 .env
   ```
2. Edit `.env` to pick your `LLM_RUNNER` (`agy`, `claude`, `codex`, `ollama`, or `openai-compat`), timezone, and optional integrations.
3. Review the step-by-step guides in [`demo-wiki/wiki/concepts/getting-started.md`](demo-wiki/wiki/concepts/getting-started.md) and [`demo-wiki/wiki/concepts/architecture.md`](demo-wiki/wiki/concepts/architecture.md).

---

## Documentation (Lives Inside `demo-wiki/`)

- [`architecture.md`](demo-wiki/wiki/concepts/architecture.md) — Container isolation, `:ro` mounts, `tmpfs` MCP configs, prompt-injection boundaries.
- [`getting-started.md`](demo-wiki/wiki/concepts/getting-started.md) — Demo mode, `.env` configuration, and first run.
- [`operations-and-patching.md`](demo-wiki/wiki/concepts/operations-and-patching.md) — Day-2 ops, upgrades, safe patching, Git backups, local OCR backfill, troubleshooting.
- [`extending-and-plugins.md`](demo-wiki/wiki/concepts/extending-and-plugins.md) — Adding MCP servers, ingestion sources, 0-token cron jobs, and custom LLM providers.
- [`contributing.md`](demo-wiki/wiki/concepts/contributing.md) — PR workflow, coding standards, zero-PII checklist, and tests.

---

## License

[MIT](LICENSE) — built for the self-hosted community.
