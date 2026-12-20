# Contributing to PaperStreetAI

Thank you for helping improve PaperStreetAI! Full contributor documentation is also browsable interactively inside [`demo-wiki/wiki/concepts/contributing.md`](demo-wiki/wiki/concepts/contributing.md).

## Core Principles

1. **Security first:** Never weaken `:ro` mounts, `tmpfs` MCP isolation, or prompt-injection boundaries without an explicit threat-model review.
2. **Zero-token by default:** If a feature can run deterministically in Python/Go/shell (OCR, syncing, briefings, formatting, context resets), do it without calling an LLM.
3. **Zero bloat:** Keep the dashboard self-contained (Python stdlib + vanilla HTML/JS/CSS) with no frontend build pipeline.
4. **Zero PII / secrets:** Never commit real emails, phone numbers, LAN IPs, domains, or tokens.

## Local Checks Before Opening a PR

```bash
# 1. Python syntax check
python3 -m py_compile dashboard/server.py scripts/*.py event-watcher/*.py event-watcher/sources/*.py telegram-bridge/*.py

# 2. Smoke-test demo mode
docker compose -f docker-compose.demo.yml up --build

# 3. Check for accidental secrets or private identifiers
git diff --cached | grep -iE "(api[_-]?key|secret|token|password|@gmail\.com|192\.168\.)" || echo "Clean"
```
