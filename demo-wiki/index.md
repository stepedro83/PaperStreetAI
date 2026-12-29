# PaperStreetAI Demo Wiki Index

> Welcome to the **interactive, self-documenting demo vault** of **PaperStreetAI**.
> Every guide below is a living Markdown note linked inside the **Knowledge Graph**.

## Syntheses
- [[syntheses/urgent-action-items|Action Items & Next Steps]] — Sample prioritized checklist rendered on the dashboard.

## Product Documentation (Concepts)
- [[concepts/getting-started|Getting Started]] — 30-second demo mode, `.env` setup, and full Docker Compose deployment.
- [[concepts/architecture|Architecture & Security Model]] — Containers, `:ro` SQLite mounts, isolated Telegram sessions, 1-tap HMAC approvals, `tmpfs` MCP isolation, and anti-prompt-injection layers.
- [[concepts/integrations-cookbook|Integrations Cookbook & Homelab Blueprints]] — Profiles and recipes for Google Workspace, GitHub, SearXNG, Brave CDP, Telegram/WhatsApp, Home Assistant, Frigate, zero-cloud car GPS tracking, `*arr` + Jellyfin, voice/SIP, and 2FA edge security.
- [[concepts/operations-and-patching|Operations, Patching & Maintenance]] — Upgrading containers, local OCR backfill, Git sync, backups, and troubleshooting.
- [[concepts/extending-and-plugins|Extending PaperStreetAI & Plugins]] — Adding custom MCP servers, ingestion sources, 0-token cron jobs, and LLM backends.
- [[concepts/contributing|Contributing Guide]] — PR workflow, coding standards, zero-PII checklist, and local verification.

## Demo Entities
- [[entities/demo-household|Demo Household (Paper Street)]] — Fictional entity showing smart-home, messaging, and document links.

## Demo Sources (Original Source Viewers)
- [[sources/demo-whatsapp-sample|Demo WhatsApp Thread]] — Sample chat note showing the WhatsApp viewer integration.
- [[sources/demo-telegram-dm-sample|Demo Telegram DM Thread]] — Sample DM-only Telegram note distilled from `:ro` SQLite storage.
- [[sources/demo-gmail-sample|Demo Gmail Thread]] — Sample email note with `thread_ids` YAML list deep-links.
- [[sources/demo-drive-ocr-sample|Demo Scanned PDF (Local OCR)]] — Sample Google Drive note flagged `needs-ocr` for zero-token Tesseract extraction.
