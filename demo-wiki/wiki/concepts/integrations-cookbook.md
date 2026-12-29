---
title: "Integrations Cookbook & Homelab Blueprints"
type: concept
status: active
tags: [docs, integrations, cookbook, smart-home, media, work, voice]
---

# Integrations Cookbook & Homelab Blueprints

> Ready-to-copy recipes for connecting **both your work and personal life** to PaperStreetAI — without weakening `:ro` isolation or leaking secrets.

Related: [[concepts/getting-started|Getting Started]] · [[concepts/architecture|Architecture & Security]] · [[concepts/extending-and-plugins|Extending & Plugins]] · [[concepts/operations-and-patching|Operations & Patching]] · [[entities/demo-household|Demo Household]] · [[sources/demo-telegram-dm-sample|Demo Telegram DM]]

---

## 1. Built-In Docker Compose Profiles

The core stack (`dashboard`, `cron`, `searxng`) runs with zero external credentials. Enable optional integrations cleanly via profiles:

```bash
# Core stack only
docker compose up -d --build

# Full self-hosted stack (pick any subset)
docker compose \
  --profile telegram \
  --profile telegram-user \
  --profile whatsapp \
  --profile watcher \
  --profile wol \
  up -d --build
```

| Profile | Container | Purpose & Security Boundary |
|---|---|---|
| *(core)* | `paperstreet-dashboard`, `paperstreet-cron`, `paperstreet-searxng` | Web UI + Canvas Graph, isolated `supercronic` worker (no `env_file`), private web search |
| `telegram` | `paperstreet-telegram-bridge` | 2-way Telegram Bot synced with Web UI + holds `SEND_CONFIRM_SECRET` for 1-tap approvals |
| `telegram-user` | `paperstreet-telegram-user-bridge` | DM-only MTProto bridge; `session.session` stays RW-only in `/app/session`, DB exposed `:ro` |
| `whatsapp` | `paperstreet-whatsapp-bridge` | Go bridge owning SQLite RW; all agents mount DB `:ro`; outbound send requires HMAC or trusted JID |
| `watcher` | `paperstreet-event-watcher` | Lightweight polling for WA/TG DMs/Gmail/HA/Frigate; zero `env_file`, delegates `/ai` to `dashboard` |
| `wol` | `paperstreet-wol-relay` | Host-network Wake-on-LAN HTTP micro-relay so Docker bridge containers can wake a sleeping GPU rig |

---

## 2. Work & Engineering Blueprint

- **GitHub / GitLab:** Keep repo notes, PR reviews, and release checklists inside your private `knowledge-wiki/` and let `event-watcher` monitor selected notifications.
- **Google Workspace (`google-workspace` MCP):** Connects Gmail, Drive, Calendar, Docs, and Sheets in single-user mode. Run `scripts/sync_drive_manifest.py` and `paperstreet-backfill` to distill specs, invoices, and meeting threads into plain Markdown.
- **Private Web Search (`paperstreet-searxng-mcp`):** Self-hosted SearXNG (`searxng` on `paperstreet-net`) with SSRF-safe page fetching — zero third-party search tracking.
- **On-Demand Browser Automation (Brave DevTools CDP):** Enable `ENABLE_BRAVE_MCP=true` and `ALLOW_BRAVE_MCP=true` strictly on trusted interactive services (`dashboard`, `telegram-bridge`) — keep `ALLOW_BRAVE_MCP=false` on `cron` and `event-watcher`.
- **Multi-Backend `LLM_RUNNER` & Local GPU:**
  - Switch between `claude` (with JSON session resume & secret stripping), `codex`, `agy`, `ollama`, or `openai-compat` (`vLLM`, `llama.cpp`, OpenRouter).
  - Use `paperstreet-llm-ctl` + `paperstreet-wol-relay` driven by `LLM_SERVER_ADDRESS` and `LLM_SERVER_MAC` to wake a local GPU rig only when needed.

---

## 3. Messaging & 1-Tap Outbound Safety

Instead of maintaining wide whitelists (`TG_USER_TRUSTED_PEERS` / `WA_TRUSTED_JIDS`), leave trusted lists **empty** and rely on **1-tap HMAC-SHA256 inline approvals** via your Telegram Bot:

- `SEND_CONFIRM_SECRET` is generated once in `.env` and injected **only** into `telegram-bridge`, `telegram-user-bridge`, and `whatsapp-bridge` (explicitly blanked on `dashboard`, `cron`, and `event-watcher`).
- `SEND_CONFIRM_TTL_MINUTES` (default `10`): how long the `✅ Confirm send` button stays valid.
- `AI_ANCHOR_WINDOW_MINUTES` (default `30`): follow-up window after an explicit `/ai` anchor command.
- Every outbound AI message is idempotently prefixed (`🤖 [AI Assistant]:`).
- See [[sources/demo-telegram-dm-sample|Demo Telegram DM Thread]] for how DM-only Telegram conversations are distilled into the vault (noisy groups/channels excluded).

---

## 4. Smart Home, NVR & Zero-Cloud Car Tracking

### Home Assistant & MQTT Telemetry
- Enable `ALLOW_HA_MCP=true` with `HA_URL` and `HA_TOKEN` **only** on trusted interactive containers (`dashboard`, `telegram-bridge`).
- `dashboard` can optionally publish system health metrics to Home Assistant via MQTT Discovery (`paperstreet_ai/telemetry`).

### Frigate NVR Alerts
- Point `FRIGATE_URL` at your Frigate instance so `event-watcher` triages high-confidence person/vehicle/pet events with sanitized metadata before alerting Telegram.

### Zero-Cloud Car Parking & Personal GPS (Any Vehicle)
Many manufacturer cloud APIs (e.g., VW WeConnect/CARIAD) block third-party logins with WAF `403` errors or omit GPS coordinates from regulatory portals. A **zero-hardware, zero-cloud** alternative uses the **Home Assistant Companion App** on Android/iOS:

1. Enable **Background Location** (*Allow all the time* + *Precise location*) and **Geocoded Location** in the Companion App.
2. Add persistent helpers (`input_number.car_parking_lat`, `input_number.car_parking_lon`, `input_datetime.car_parking_timestamp`, `input_text.car_parking_address`, `input_text.car_parking_map`).
3. Trigger an automation when `binary_sensor.<phone>_android_auto` transitions `on → off` (or on car Bluetooth disconnect):
   - Call `notify.mobile_app_<phone>` with `message: request_location_update`.
   - Wait 10s, update `device_tracker.car_parking` via `device_tracker.see`, and store the geocoded address + Google Maps link.
4. Restore the pin on `homeassistant` `start` when `lat`/`lon != 0`.

Once documented in your wiki, your assistant can answer *"Where did I park?"* and *"Where am I?"* directly from Home Assistant with zero cloud dependencies.

---

## 5. Self-Hosted Media Stack (`*arr` + Jellyfin)

Run your favorite media containers on the same Docker host or NAS and control them from chat or zero-token scripts:

- **Movies / Series / Music:** Radarr, Sonarr, Lidarr, Bazarr, Prowlarr, Seerr, Maintainerr, Jellyfin, and Music Assistant.
- **Zero-Token Tidal → Lidarr Sync:** `scripts/tidal_lidarr_sync.py` reads Music Assistant's Tidal library strictly `:ro` (no separate Tidal OAuth needed) and queues missing artists in Lidarr.
- **Automated Reclamation:** Pair **Seerr** (request portal) with **Maintainerr** (unwatched media cleanup rules) so disk usage stays healthy automatically.

---

## 6. Voice, Mobile, Printing, Finance & Edge Security

- **Voice & Audio:** Unified Gemini TTS/STT (`telegram-bridge/tg_tts.py`) for voice replies; optional direct **SIP voice bridge** for inbound/outbound live calls with caller-ID allowlisting.
- **Mobile & PWA:** Install the single-file dashboard as a mobile PWA or connect a native Android / Android Auto client via `MOBILE_API_TOKEN`.
- **Containerized Printing:** Expose a local CUPS container on `paperstreet-net` so your assistant can print PDFs and scanned forms on your LAN printer.
- **Read-Only Finance MCPs (Optional):** Keep any brokerage/portfolio MCP (e.g., IBKR hosted MCP) strictly read-only and mounted only on trusted interactive containers (`ALLOW_IBKR_MCP=true`).
- **Reverse Proxy, 2FA & VPN Split-DNS:** Put **Caddy** (internal CA or ACME) + **Authelia 2FA** (TOTP/Passkeys) in front of all web services, set a configurable `HOMELAB_DOMAIN` (default `paperstreet.home.arpa`), and expose zero internal bridge ports to the public internet.
