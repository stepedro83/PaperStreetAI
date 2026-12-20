---
title: "Operations, Patching & Maintenance"
type: concept
status: active
tags: [docs, operations, patching, backup, ocr, troubleshooting]
---

# Operations, Patching & Maintenance

Related: [[concepts/architecture|Architecture & Security]] · [[concepts/getting-started|Getting Started]] · [[sources/demo-drive-ocr-sample|Demo OCR Note]]

## Updating & Patching Safely

1. Pull the latest upstream changes:
   ```bash
   git pull origin main
   ```
2. Review any new keys in `.env.example` and merge them into your `.env`.
3. Rebuild only the changed services (avoids touching unrelated long-running tunnels):
   ```bash
   docker compose up -d --build dashboard event-watcher
   ```
4. Check container health and logs:
   ```bash
   docker compose ps
   docker compose logs --tail=50 dashboard event-watcher
   ```

## Zero-Token Context Auto-Reset

Keep token usage low by scheduling a nightly reset of the shared chat `conversation_id` (while keeping visible chat history intact in the UI):

```bash
python3 telegram-bridge/shared_chat.py --auto-reset --min-idle-hours 4 --max-turns 40
```

## Local OCR Backfill (0 LLM Tokens)

When scanned PDFs from Google Drive are flagged `needs-ocr`, run local Tesseract OCR:

```bash
python3 scripts/ocr_note.py wiki/sources/your-scanned-note.md
```

## Backups & Wiki Single Source of Truth

- Keep your private `knowledge-wiki/` in a self-hosted bare Git repo (or private remote) and sync periodically with `scripts/wiki_git_sync.sh`.
- Back up `.env` and `state/` (encrypted) separately from the wiki repository.
