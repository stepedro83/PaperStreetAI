<div align="center">

# 🫧 PaperStreetAI

### *First rule of self-hosting: your private data never leaves Paper Street.*

**Everything you know — remembered, updated, and acted on privately, for life and work.**  
Self-updating personal AI memory • Gmail, Drive, WhatsApp, Telegram, GitHub, Home Assistant, Frigate &amp; `*arr` • Pure Python stdlib core • Hybrid GPU ↔ Cloud.

[![License: MIT](https://img.shields.io/badge/License-MIT-f472b6.svg?style=flat-square)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-fb7185.svg?style=flat-square)](pyproject.toml)
[![Zero PyPI Deps](https://img.shields.io/badge/Core%20Dependencies-0%20(stdlib)-34d399.svg?style=flat-square)](pyproject.toml)
[![Docker Compose](https://img.shields.io/badge/Deploy-Docker%20Compose-38bdf8.svg?style=flat-square)](docker-compose.yml)
[![CI](https://github.com/stepedro83/PaperStreetAI/actions/workflows/ci.yml/badge.svg)](https://github.com/stepedro83/PaperStreetAI/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/stepedro83/PaperStreetAI?label=release&color=f472b6&style=flat-square)](https://github.com/stepedro83/PaperStreetAI/tags)
[![Website](https://img.shields.io/badge/Website-GitHub%20Pages-f472b6?style=flat-square&logo=githubpages&logoColor=white)](https://stepedro83.github.io/PaperStreetAI/)

🌐 **[Live Project Page & Interactive Tour](https://stepedro83.github.io/PaperStreetAI/)**

</div>

---

## Why PaperStreetAI?

Most personal AI setups dump raw emails, chats, and PDFs into a heavy black-box vector DB — or hand an unguarded agent full write access to your life.

**PaperStreetAI** flips the model:
- **Compiled, human-readable memory:** incoming signals (Gmail, Drive, WhatsApp, OCR scans, voice notes) are distilled into a plain, Git-versioned **Markdown Knowledge Graph** with `[[wikilinks]]` and local hybrid RAG.
- **Zero-token wherever an LLM isn't needed:** local Tesseract OCR, deterministic Morning Briefing, automatic expired-item pruning, nightly context reset, and Git sync all run at **0 LLM tokens**.
- **Hybrid Local ↔ Cloud Intelligence:** run on a local GPU (Strata / Ollama / vLLM) with **Wake-on-LAN** auto-wake and bidirectional fallback to cloud models (`agy`, `claude`, `codex`, OpenAI-compatible).
- **Defense-in-Depth by default:** `:ro` kernel mounts for WhatsApp SQLite, `tmpfs` MCP configs, prompt-injection sanitization with randomized XML boundaries, and zero external Python dependencies in the core package.

---

## 🤖 Install with Your AI Agent (Recommended)

Don't waste 30 minutes reading manual setup docs — hand this prompt directly to **Antigravity, Claude Code, Codex, OpenCode, or Cursor**:

```text
Install and configure PaperStreetAI (https://github.com/stepedro83/PaperStreetAI) for my environment.

Follow these steps:
1. Ask me 4 quick questions before writing any config:
   - Do I want the 30-second zero-credentials demo, the standalone Python package (`paperstreet-ai`), or the full Docker homelab stack?
   - Where should my Git-backed `knowledge-wiki` live?
   - Which LLM backend do I want to use (`ollama` / `openai-compat` local GPU, `agy`, `claude`, `codex`, or hybrid local+cloud with fallback)?
   - Which optional integrations should be enabled (Telegram Bot, Telegram User DM-only bridge, Home Assistant, Gmail/Calendar/Drive, WhatsApp read-only, SearXNG web search, Wake-on-LAN GPU wake)?
2. Clone the repo (or install the package with `pip install --no-deps git+https://github.com/stepedro83/PaperStreetAI.git`).
3. Create `.env` from `.env.example` with `chmod 600 .env`, filling in only the integrations I chose — NEVER print or commit secrets.
4. Start the stack (or demo) and verify end-to-end health:
   - `python3 -c "import paperstreet, paperstreet.tools; print('OK')"`
   - `paperstreet-prune-urgent --dry-run`
   - `paperstreet-briefing --dry-run`
5. Report the live dashboard URL and a short summary of what's active.
```

> **Tip:** Already have your own homelab repo? Ask your agent to install `paperstreet-ai` directly from GitHub into your container image (`uv pip install --system --no-deps git+https://github.com/stepedro83/PaperStreetAI.git`) so your homelab stays 100% deduplicated.

---

## 📸 Screenshots

*Captured directly from the zero-credential `demo-wiki` sandbox — zero personal data.*

<table>
<tr>
<td width="50%" align="center">
<img src="docs/screenshots/dashboard-marla.png" alt="PaperStreetAI Dashboard & Marla Chat" />
<br /><sub><b>Marla Chat, Action Items &amp; Live Service Badges</b></sub>
</td>
<td width="50%" align="center">
<img src="docs/screenshots/knowledge-graph.png" alt="Interactive Knowledge Graph" />
<br /><sub><b>Interactive Canvas Knowledge Graph</b></sub>
</td>
</tr>
<tr>
<td width="50%" align="center">
<img src="docs/screenshots/knowledge-note.png" alt="Compiled Markdown Note Viewer" />
<br /><sub><b>Compiled Markdown Note Viewer &amp; Wikilinks</b></sub>
</td>
<td width="50%" align="center">
<img src="docs/screenshots/llm-routing.png" alt="Hybrid Local GPU and Cloud LLM Routing" />
<br /><sub><b>Hybrid Local GPU ↔ Cloud Routing, WoL &amp; Backfill</b></sub>
</td>
</tr>
</table>

---

## ✨ What's Inside

<table>
<tr>
<td width="50%">

### 🧠 Compiled Wiki & Auto-Pruning
- Plain Markdown vault (`entities/`, `concepts/`, `sources/`, `syntheses/`)
- Interactive **Canvas Knowledge Graph** with golden RAG highlighting
- **Auto-pruning** of expired urgent items & duplicates (`paperstreet-prune-urgent`)
- Read-only **Original Source Viewer** (WhatsApp threads, Gmail & Drive links)

</td>
<td width="50%">

### ⚡ Hybrid Local GPU ↔ Cloud
- 4 routing modes: `local`, `auto` (Local → Cloud), `cloud_first` (Cloud → Local), `cloud`
- **Host-network WoL Relay** (`paperstreet-wol-relay`) wakes sleeping GPU rigs from Docker bridge containers
- Full **tool-calling parity** for local models (`paperstreet.tools`): Wiki RAG, Home Assistant, Google Workspace, WhatsApp, SearXNG, SIP Voice

</td>
</tr>
<tr>
<td width="50%">

### 🛡️ Defense-in-Depth Security
- WhatsApp & Telegram User (DM-only MTProto) SQLite stores mounted **read-only (`:ro`)** at the kernel level
- Strict per-container `tmpfs` MCP isolation: `cron` & `event-watcher` have zero privileged MCPs (no HA, browser CDP, IBKR, or WA-send); trusted `/ai` commands delegate to `dashboard` over an authenticated internal API
- Pre-LLM Unicode & prompt-injection sanitizer (`scripts/sanitize.py`)
- Randomized untrusted XML delimiters, **1-tap HMAC-SHA256 Telegram inline confirmation** (`scripts/send_confirm.py`, configurable `SEND_CONFIRM_TTL_MINUTES` & `AI_ANCHOR_WINDOW_MINUTES`), and mandatory AI outbound prefix
- Zero exposed ports behind reverse proxy + 2FA

</td>
<td width="50%">

### 💸 Zero-Token Automation
- **Local Tesseract OCR** (`ita+eng+deu+fra`) — 0 tokens
- **Morning Briefing** (Calendar + open urgents + Home Assistant) — 0 tokens
- **Nightly context auto-reset** (keeps UI chat visible, resets model session) — 0 tokens
- **Zero-bloat UI**: single-file Python/HTML/JS dashboard (gzip + stale-while-revalidate + pruned `core` graph + 0% idle canvas) + installable PWA

</td>
</tr>
</table>

---

## Architecture

```mermaid
flowchart LR
    subgraph Channels["Channels"]
        Web["Web Dashboard / PWA"]
        TG["Telegram Bot"]
        Mobile["Mobile / Voice / SIP"]
    end

    subgraph Core["Hardened Runtime (paperstreet-ai)"]
        subgraph Trusted["Trusted Interactive (Full MCPs)"]
            Dash["Dashboard + Canvas Graph"]
            TGB["Telegram Bridge (shared_chat)"]
        end
        subgraph Isolated["Isolated Workers (No HA / Brave / IBKR / WA-Send)"]
            EW["Event Watcher (WA / Gmail / HA / Frigate)"]
            Cron["Supercronic (Backfill / Weaver / Briefing / Prune)"]
        end
        Router["Hybrid LLM Router + Tools"]
    end

    subgraph Compute["Pluggable LLMs"]
        Local["Local GPU (Strata / Ollama / vLLM) + WoL Relay"]
        Cloud["Cloud (agy / Claude / Codex / OpenAI-compat)"]
    end

    subgraph Data["Local Single Source of Truth"]
        Wiki["Git Markdown Wiki + Hybrid RAG"]
        WA["WhatsApp Bridge (:ro SQLite)"]
        TGUser["Telegram User Bridge (:ro DM SQLite)"]
        Search["Self-Hosted SearXNG MCP"]
    end

    Web <--> Dash
    TG <--> TGB
    Mobile <--> Dash
    Dash <-->|"2-way sync, 0 tokens"| TGB
    EW -->|"trusted /ai (Bearer API)"| Dash
    EW -->|"untrusted events (sanitized)"| Router
    Cron -->|"0-token preflight"| Router
    Dash <--> Router
    TGB <--> Router
    Router <--> Local
    Router <--> Cloud
    Router --> Wiki
    Router --> Search
    WA -.->|":ro mount"| EW
    WA -.->|":ro mount"| Cron
    WA -.->|":ro mount"| Dash
    TGUser -.->|":ro mount"| EW
    TGUser -.->|":ro mount"| Cron
    TGUser -.->|":ro mount"| Dash
```

---

## 📦 Installable Python Package & CLIs

The core library (`paperstreet/`) has **zero external Python dependencies** (pure stdlib) and installs cleanly anywhere:

```bash
pip install --no-deps git+https://github.com/stepedro83/PaperStreetAI.git
```

| CLI Command | Purpose |
|---|---|
| `paperstreet-briefing` | Zero-token Morning Briefing (Google Calendar + open urgents + Home Assistant) |
| `paperstreet-prune-urgent` | Deterministically prunes expired (`>2d`) & duplicate entries in `urgent-action-items.md` |
| `paperstreet-backfill` | Local LLM backfill for Gmail, Google Drive & WhatsApp SQLite (`:ro`) |
| `paperstreet-weave` | Local LLM Knowledge Graph weaver (links entities, concepts & deadlines) |
| `paperstreet-searxng-mcp` | Zero-dependency MCP stdio server for self-hosted SearXNG web search + SSRF-safe fetch |
| `paperstreet-wol-relay` | Minimal host-network Wake-on-LAN HTTP micro-relay for Docker bridge containers |
| `paperstreet-llm-ctl` | Checks health or wakes a local OpenAI-compatible GPU LLM server via `LLM_SERVER_ADDRESS` / Wake-on-LAN |

---

## 🐳 Full Docker Homelab Stack

`docker-compose.yml` ships ready to run with zero missing files — core services start immediately, and optional integrations toggle cleanly via profiles. Supports configurable **`WIKI_LANGUAGE`** (default `English`), **`PUID`/`PGID`** (for NAS bind-mount permissions), and tagged releases (e.g. `v0.4.0`).

```bash
cp .env.example .env && chmod 600 .env
# Core stack (Dashboard + Supercronic + SearXNG)
docker compose up -d --build

# Or enable optional profiles (pick any subset)
docker compose --profile telegram --profile telegram-user \
  --profile whatsapp --profile watcher --profile wol up -d --build
```

### Supported LLM Backends (`LLM_RUNNER`)

| Value | Backend | Used by |
|---|---|---|
| `agy` | Antigravity CLI (default) | Telegram, Dashboard, Watcher, Cron, Custom Import/Weave |
| `claude` | Claude Code CLI (`claude -p --output-format json` with session resume) | Telegram, Watcher, Cron, Custom Import/Weave |
| `codex` | OpenAI Codex CLI (`codex exec`) | Telegram, Watcher, Cron, Custom Import/Weave |
| `ollama` / `openai-compat` | Any OpenAI-compatible HTTP endpoint (`OPENAI_BASE_URL`) | Telegram, Watcher, Cron, Backfill, Weave |
| `local` / `auto` / `cloud_first` | Local GPU (`LLM_SERVER_ADDRESS`) with optional WoL & cloud fallback | Backfill, Weave, Cron, Custom Weave |

---

## ⚡ 30-Second Interactive Demo (Zero Credentials)

Want to click around first? Spin up the self-contained demo with the interactive Knowledge Graph and built-in documentation vault:

```bash
git clone https://github.com/stepedro83/PaperStreetAI.git && cd PaperStreetAI
docker compose -f docker-compose.demo.yml up --build
```

Open **`http://127.0.0.1:8088`** → **Knowledge Base**.

---

## 📚 Self-Documenting Vault (`demo-wiki/`)

- [`architecture.md`](demo-wiki/wiki/concepts/architecture.md) — Container isolation, `:ro` mounts, isolated Telegram sessions, 1-tap HMAC approvals, `tmpfs` MCP configs, prompt-injection boundaries.
- [`integrations-cookbook.md`](demo-wiki/wiki/concepts/integrations-cookbook.md) — Copy-ready blueprints for work & home: Docker profiles, Google Workspace, GitHub, SearXNG, Brave CDP, Home Assistant, Frigate, zero-cloud car GPS tracking, `*arr` + Jellyfin, voice/SIP, printing & 2FA edge security.
- [`getting-started.md`](demo-wiki/wiki/concepts/getting-started.md) — Demo mode, `.env` configuration, and first run.
- [`operations-and-patching.md`](demo-wiki/wiki/concepts/operations-and-patching.md) — Day-2 ops, upgrades, safe patching, Git backups, local OCR backfill.
- [`extending-and-plugins.md`](demo-wiki/wiki/concepts/extending-and-plugins.md) — Adding MCP servers, ingestion sources, 0-token cron jobs, and custom LLM providers.
- [`contributing.md`](demo-wiki/wiki/concepts/contributing.md) — PR workflow, coding standards, zero-PII checklist, and tests.
- **Optional DM-only Telegram User Bridge**: `telegram-user-bridge/`, `docker/telegram-user-bridge.Dockerfile`, `scripts/telegram_user_mcp.py`, `scripts/setup-tg-user-auth.sh`, and `event-watcher/sources/telegram_user.py` — isolated MTProto container keeping `session.session` RW-only inside the bridge while exposing personal DMs `:ro` to agents (groups/channels/bots excluded).
- **Zero-token media & audio helpers**: `scripts/tidal_lidarr_sync.py` (syncs Music Assistant's Tidal library to Lidarr in `:ro` mode, zero Tidal OAuth) and unified Gemini TTS / STT (`telegram-bridge/tg_tts.py`).

---

<div align="center">

**[MIT License](LICENSE)** — Built for the self-hosted community.

</div>
