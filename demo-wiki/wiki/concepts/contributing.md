---
title: "Contributing Guide"
type: concept
status: active
tags: [docs, contributing, oss, testing]
---

# Contributing to PaperStreetAI

Related: [[concepts/extending-and-plugins|Extending & Plugins]] · [[concepts/operations-and-patching|Operations & Patching]]

## Principles

1. **Security first:** Never weaken `:ro` mounts, `tmpfs` MCP isolation, or prompt-injection sanitization.
2. **Zero-token by default:** Solve deterministically in code before reaching for an LLM.
3. **Zero frontend bloat:** Keep `dashboard/server.py` self-contained without npm/React build steps.
4. **Zero PII / secrets:** Never commit real emails, phone numbers, LAN IPs, domains, tokens, or personal notes.

## Pull Request Checklist

- [ ] Python syntax passes: `python3 -m py_compile dashboard/server.py scripts/*.py`
- [ ] Demo mode boots cleanly: `docker compose -f docker-compose.demo.yml up --build`
- [ ] New settings added to `.env.example` with safe defaults
- [ ] Documentation updated inside `demo-wiki/wiki/concepts/`
- [ ] Diff checked for accidental secrets or private data
