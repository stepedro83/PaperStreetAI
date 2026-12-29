---
title: "Getting Started"
type: concept
status: active
tags: [docs, quickstart, setup, docker]
---

# Getting Started with PaperStreetAI

> *"First rule of self-hosting: your private data never leaves Paper Street."*

Related: [[concepts/architecture|Architecture & Security]] · [[concepts/integrations-cookbook|Integrations Cookbook]] · [[concepts/operations-and-patching|Operations & Patching]] · [[concepts/extending-and-plugins|Extending & Plugins]]

## 1. 30-Second Interactive Demo (No Credentials)

Run the dashboard against this self-documenting `demo-wiki/`:

```bash
git clone https://github.com/stepedro83/PaperStreetAI.git
cd PaperStreetAI
docker compose -f docker-compose.demo.yml up --build
```

Open **`http://127.0.0.1:8088`**. You can browse all docs, search with golden Knowledge Graph highlighting, and inspect demo source links immediately.

## 2. Full Homelab Deployment

1. Create your private environment file:
   ```bash
   cp .env.example .env && chmod 600 .env
   ```
2. Choose your LLM backend in `.env`:
   - `LLM_RUNNER=ollama` (100% local, zero API cost)
   - `LLM_RUNNER=openai-compat` (any OpenAI-compatible server: vLLM, LM Studio, OpenRouter)
   - `LLM_RUNNER=claude` / `LLM_RUNNER=codex` / `LLM_RUNNER=agy`
3. Create a **separate private Git repository** for your real `knowledge-wiki/` (never mix personal notes with this public repo) and point `WIKI_DIR` to it.
4. Configure `WIKI_LANGUAGE` (default `English`) and `PUID`/`PGID` (default `1000`, useful for NAS bind mounts), then start either the core stack or optional profiles (`telegram`, `telegram-user`, `whatsapp`, `watcher`, `wol`) — see [[concepts/integrations-cookbook|Integrations Cookbook]].
5. Put a reverse proxy with 2FA (e.g., Caddy + Authelia) in front of the dashboard before accessing it from your LAN or VPN.
