#!/usr/bin/env bash
# ==============================================================================
# PaperStreetAI Unified Authentication & Onboarding Wizard
# ==============================================================================
# Manages all 4 authentication providers from one place:
#   1. .env (Telegram Bot token, Google OAuth client, user email, timezone)
#   2. Telegram chat_id auto-discovery (strict single-user whitelist)
#   3. Antigravity CLI (`agy`) login inside ./state/agy
#   4. Google Workspace OAuth token inside ./state/google
#   5. WhatsApp Read-Only QR pairing inside ./state/whatsapp
#
# Usage:
#   ./scripts/setup-auth.sh --check   # Show auth status table only
#   ./scripts/setup-auth.sh           # Interactive setup for missing items
# ==============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${REPO_DIR}/.env"
STATE_DIR="${REPO_DIR}/state"
COMPOSE_FILE="${REPO_DIR}/docker-compose.yml"
CHECK_ONLY=false

if [[ "${1:-}" == "--check" ]]; then
  CHECK_ONLY=true
fi

# Ensure Docker CLI is in PATH on macOS Docker Desktop as well as Linux
export PATH="/Applications/Docker.app/Contents/Resources/bin:/usr/local/bin:/opt/homebrew/bin:${PATH}"

mkdir -p "${STATE_DIR}"/{agent/antigravity-cli,agent/config,google/credentials,whatsapp,telegram,watcher,brave}
chmod 700 "${STATE_DIR}" "${STATE_DIR}"/agy "${STATE_DIR}"/google "${STATE_DIR}"/whatsapp "${STATE_DIR}"/telegram "${STATE_DIR}"/watcher "${STATE_DIR}"/brave

ok()   { printf "  [OK]   %s\n" "$1"; }
miss() { printf "  [MISS] %s\n" "$1"; }
info() { printf "  [INFO] %s\n" "$1"; }

set_env_var() {
  local key="$1" val="$2"
  python3 - "$ENV_FILE" "$key" "$val" <<'PY'
import sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(path, "r", encoding="utf-8").read().splitlines()
found = False
out = []
for line in lines:
    if line.startswith(f"{key}="):
        out.append(f"{key}={val}")
        found = True
    else:
        out.append(line)
if not found:
    out.append(f"{key}={val}")
with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
PY
  chmod 600 "${ENV_FILE}"
}

load_env() {
  if [[ -f "${ENV_FILE}" ]]; then
    chmod 600 "${ENV_FILE}"
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
    return 0
  fi
  return 1
}

check_status() {
  ENV_OK=false; TG_TOKEN_OK=false; TG_CHAT_OK=false; GOOGLE_CLIENT_OK=false
  AGY_OK=false; GOOGLE_TOKEN_OK=false; WA_OK=false; HA_OK=false

  echo ""
  echo "=== PaperStreetAI Authentication Status ==="

  if load_env; then
    ENV_OK=true
    ok ".env present (chmod 600, USER_EMAIL=${USER_EMAIL:-unset})"
  else
    miss ".env missing (will create from .env.example)"
  fi

  if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && "${TELEGRAM_BOT_TOKEN}" != "CHANGE_ME" ]]; then
    TG_TOKEN_OK=true
    ok "Telegram bot token set"
  else
    miss "Telegram bot token (TELEGRAM_BOT_TOKEN)"
  fi

  if [[ -n "${TELEGRAM_ALLOWED_CHAT_ID:-}" && "${TELEGRAM_ALLOWED_CHAT_ID}" != "0" ]]; then
    TG_CHAT_OK=true
    ok "Telegram whitelist chat_id set (${TELEGRAM_ALLOWED_CHAT_ID})"
  else
    miss "Telegram whitelist chat_id (TELEGRAM_ALLOWED_CHAT_ID)"
  fi

  if [[ -n "${GOOGLE_OAUTH_CLIENT_ID:-}" && "${GOOGLE_OAUTH_CLIENT_ID}" != "CHANGE_ME" && -n "${GOOGLE_OAUTH_CLIENT_SECRET:-}" && "${GOOGLE_OAUTH_CLIENT_SECRET}" != "CHANGE_ME" ]]; then
    GOOGLE_CLIENT_OK=true
    ok "Google OAuth client credentials set in .env"
  else
    miss "Google OAuth client credentials (GOOGLE_OAUTH_CLIENT_ID / SECRET)"
  fi

  if [[ -d "${STATE_DIR}/agent/antigravity-cli" ]] && [[ -n "$(ls -A "${STATE_DIR}/agent/antigravity-cli" 2>/dev/null)" ]]; then
    AGY_OK=true
    ok "Antigravity CLI state present (${STATE_DIR}/agy)"
  else
    miss "Antigravity CLI login (${STATE_DIR}/agy)"
  fi

  GOOGLE_CRED_FILE="${STATE_DIR}/google/credentials/${USER_EMAIL:-you@example.com}.json"
  if [[ -f "${GOOGLE_CRED_FILE}" ]]; then
    GOOGLE_TOKEN_OK=true
    ok "Google Workspace OAuth token present (${USER_EMAIL})"
  else
    miss "Google Workspace OAuth token (${GOOGLE_CRED_FILE})"
  fi

  if [[ -f "${STATE_DIR}/whatsapp/whatsapp.db" ]]; then
    WA_OK=true
    ok "WhatsApp Read-Only session paired (${STATE_DIR}/whatsapp/whatsapp.db)"
  else
    miss "WhatsApp QR pairing (${STATE_DIR}/whatsapp/whatsapp.db)"
  fi

  if [[ -n "${HA_URL:-}" && -n "${HA_TOKEN:-}" && "${HA_TOKEN}" != "CHANGE_ME" ]]; then
    HA_OK=true
    ok "Home Assistant configured (${HA_URL})"
  else
    info "Home Assistant not configured (optional — HA_URL / HA_TOKEN)"
  fi
}

check_status

if [[ "${CHECK_ONLY}" == "true" ]]; then
  exit 0
fi

echo ""
echo "=== Interactive Setup Wizard ==="

# Step 1: Create & populate .env
if [[ "${ENV_OK}" != "true" ]]; then
  cp "${REPO_DIR}/.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  info "Created ${ENV_FILE} from .env.example (chmod 600)"
  load_env || true
fi

if [[ "${USER_EMAIL:-you@example.com}" == "you@example.com" ]]; then
  read -r -p "1) Your Google email (USER_EMAIL): " val
  [[ -n "${val}" ]] && set_env_var "USER_EMAIL" "${val}"
  read -r -p "   Timezone [Europe/Zurich]: " tz
  set_env_var "TIMEZONE" "${tz:-Europe/Zurich}"
  read -r -p "   Path to private knowledge-wiki repo [../knowledge-wiki]: " wdir
  set_env_var "WIKI_DIR" "${wdir:-../knowledge-wiki}"
  load_env
fi

# Step 2: Telegram Bot token + chat_id auto-discovery
if [[ "${TG_TOKEN_OK}" != "true" ]]; then
  echo ""
  echo "2) Telegram Bot (create one via @BotFather -> /newbot):"
  read -r -s -p "   Paste TELEGRAM_BOT_TOKEN (hidden, Enter to skip): " tg_tok
  echo ""
  if [[ -n "${tg_tok}" ]]; then
    set_env_var "TELEGRAM_BOT_TOKEN" "${tg_tok}"
    load_env
    TG_TOKEN_OK=true
  fi
fi

if [[ "${TG_TOKEN_OK}" == "true" && "${TG_CHAT_OK}" != "true" ]]; then
  echo ""
  echo "   Send /start to your Telegram bot now, then press Enter to auto-discover your chat_id..."
  read -r _
  CHAT_ID="$(python3 - "${TELEGRAM_BOT_TOKEN}" <<'PY'
import json, sys, urllib.request
tok = sys.argv[1]
try:
    with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/getUpdates?limit=20", timeout=15) as r:
        data = json.loads(r.read().decode())
    for u in reversed(data.get("result", [])):
        msg = u.get("message") or u.get("edited_message") or {}
        cid = (msg.get("chat") or {}).get("id")
        if cid:
            print(cid)
            break
except Exception:
    pass
PY
)"
  if [[ -n "${CHAT_ID}" ]]; then
    set_env_var "TELEGRAM_ALLOWED_CHAT_ID" "${CHAT_ID}"
    load_env
    ok "Discovered and saved TELEGRAM_ALLOWED_CHAT_ID=${CHAT_ID}"
  else
    miss "No message found yet. Re-run setup-auth.sh after sending /start to your bot."
  fi
fi

# Step 3: Google OAuth Client ID/Secret + Token
if [[ "${GOOGLE_CLIENT_OK}" != "true" ]]; then
  echo ""
  echo "3) Google Workspace OAuth (Google Cloud Console -> Desktop App credentials):"
  read -r -p "   GOOGLE_OAUTH_CLIENT_ID (Enter to skip): " gid
  if [[ -n "${gid}" ]]; then
    read -r -s -p "   GOOGLE_OAUTH_CLIENT_SECRET (hidden): " gsec
    echo ""
    set_env_var "GOOGLE_OAUTH_CLIENT_ID" "${gid}"
    set_env_var "GOOGLE_OAUTH_CLIENT_SECRET" "${gsec}"
    load_env
    GOOGLE_CLIENT_OK=true
  fi
fi

# Step 4: Antigravity CLI login inside Docker
if [[ "${AGY_OK}" != "true" ]]; then
  echo ""
  echo "4) Antigravity CLI login (persisted in ./state/agy):"
  read -r -p "   Launch interactive container login now? [y/N] " ans
  if [[ "${ans}" =~ ^[Yy]$ ]]; then
    docker compose -f "${COMPOSE_FILE}" run --rm cron agy
  fi
fi

# Step 5: Google Workspace OAuth token
if [[ "${GOOGLE_TOKEN_OK}" != "true" ]]; then
  echo ""
  echo "5) Google Workspace OAuth token (persisted in ./state/google):"
  echo "   Option A: Import an existing ~/.google_workspace_mcp/credentials/${USER_EMAIL}.json"
  echo "   Option B: Run interactive auth inside container"
  read -r -p "   Choose [a/b/skip]: " gans
  if [[ "${gans}" =~ ^[Aa]$ ]]; then
    read -r -p "   Path to existing credentials JSON: " gpath
    gpath="${gpath/#\~/$HOME}"
    if [[ -f "${gpath}" ]]; then
      cp "${gpath}" "${STATE_DIR}/google/credentials/${USER_EMAIL}.json"
      chmod 600 "${STATE_DIR}/google/credentials/${USER_EMAIL}.json"
      ok "Imported Google OAuth token into ${STATE_DIR}/google/credentials/"
    else
      miss "File not found: ${gpath}"
    fi
  elif [[ "${gans}" =~ ^[Bb]$ ]]; then
    docker compose -f "${COMPOSE_FILE}" run --rm -p 8000:8000 cron agy
  fi
fi

# Step 6: WhatsApp Read-Only QR pairing
if [[ "${WA_OK}" != "true" ]]; then
  echo ""
  echo "6) WhatsApp Read-Only pairing (persisted in ./state/whatsapp):"
  read -r -p "   Start WhatsApp QR pairing now? (Ctrl+C after sync completes) [y/N] " wans
  if [[ "${wans}" =~ ^[Yy]$ ]]; then
    docker compose -f "${COMPOSE_FILE}" run --rm whatsapp-bridge
  fi
fi

# Step 7: Optional Home Assistant MCP (only exposed to telegram-bridge)
if [[ "${HA_OK}" != "true" ]]; then
  echo ""
  echo "7) Optional Home Assistant MCP (Profile -> Security -> Create Long-Lived Access Token):"
  read -r -p "   Configure Home Assistant now? [y/N] " hans
  if [[ "${hans}" =~ ^[Yy]$ ]]; then
    read -r -p "   HA_URL [http://host.docker.internal:8123]: " ha_url
    ha_url="${ha_url:-http://host.docker.internal:8123}"
    read -r -s -p "   Paste HA_TOKEN (hidden): " ha_tok
    echo ""
    if [[ -n "${ha_tok}" ]]; then
      set_env_var "HA_URL" "${ha_url}"
      set_env_var "HA_TOKEN" "${ha_tok}"
      load_env
      ok "Saved HA_URL and HA_TOKEN to .env (chmod 600)"
      echo "   Tip: Enable 'Model Context Protocol Server' in HA Settings -> Devices & Services."
    fi
  fi
fi

check_status

echo ""
echo "Next steps:"
echo "  docker compose up -d --build                      # Core: WhatsApp R/O + Cron + Telegram"
echo "  docker compose --profile watcher up -d --build    # Optional: + Real-Time Event Watcher"
