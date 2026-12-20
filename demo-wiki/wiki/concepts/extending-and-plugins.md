---
title: "Extending PaperStreetAI & Plugins"
type: concept
status: active
tags: [docs, plugins, mcp, llm, extending]
---

# Extending PaperStreetAI & Plugins

Related: [[concepts/architecture|Architecture & Security]] · [[concepts/contributing|Contributing Guide]]

## 1. Adding or Switching an LLM Backend

PaperStreetAI isolates LLM invocations behind `scripts/llm_runner.py`. Test any backend from the CLI:

```bash
LLM_RUNNER=ollama OLLAMA_MODEL=llama3.2 python3 scripts/llm_runner.py "Summarize today's notes"
```

To add a new provider, implement a small `_run_<provider>()` handler in `scripts/llm_runner.py` returning:
`{"ok": bool, "text": str, "conversation_id": str | None, "runner": str, "error": str | None}`.

## 2. Adding a New Event Watcher Source

Create a new file under `event-watcher/sources/<your_source>.py` exposing:
- `name = "<your_source>"`
- `collect_ready_events(self, state, now_epoch) -> (list[(label, prompt)], state_changed_bool)`

Register it in `event-watcher/event_watcher.py` and keep polling lightweight (`mtime`/signature checks first).

## 3. Adding an MCP Server

- Place privileged MCP servers **only** inside interactive trusted containers (`telegram-bridge` / CLI), never in untrusted-input workers (`cron`, `event-watcher`).
- Document every new env variable in `.env.example` with a safe default (`false` / empty).

## 4. Adding a Zero-Token Cron Job

Prefer plain Python scripts scheduled in `docker/crontab` (via `supercronic`). If the job must call an LLM, gate it through `scripts/quota_check.py` first.
