# Vault Schema

PaperStreetAI stores compiled knowledge in plain, Git-versioned Markdown:

- `index.md` — Master catalog of all pages (used for navigation and quick discovery).
- `log.md` — Append-only chronological operation log.
- `wiki/concepts/` — Durable guides, runbooks, architecture notes, and recurring topics.
- `wiki/entities/` — People, organizations, devices, accounts, and properties.
- `wiki/sources/` — Compiled summaries of individual external sources (emails, chats, PDFs, statements).
- `wiki/syntheses/` — Cross-source dashboards and timelines (e.g. `urgent-action-items.md`).

Use `[[folder/slug|Display Label]]` wikilinks to connect pages in the interactive Knowledge Graph.
