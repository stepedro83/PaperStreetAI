#!/usr/bin/env bash
# Unified container entrypoint for paperstreet-runtime services (cron, telegram-bridge, event-watcher).
# Auto-renders MCP & Telegram configs from .env and links user skills from $WIKI_DIR/skills/.
set -euo pipefail

HOME_DIR="${HOME:-/home/paperstreet}"
HOMELAB_DIR="${HOMELAB_DIR:-${HOME_DIR}/app}"
WIKI_DIR="${WIKI_DIR:-${HOME_DIR}/knowledge-wiki}"
GEMINI_CONFIG_DIR="${HOME_DIR}/.gemini/config"
TELEGRAM_CONFIG_DIR="${TELEGRAM_CONFIG_DIR:-${HOME_DIR}/.config/paperstreet-telegram}"
WATCHER_CONFIG_DIR="${WATCHER_CONFIG_DIR:-${HOME_DIR}/.config/paperstreet-watcher}"

mkdir -p "${GEMINI_CONFIG_DIR}" "${TELEGRAM_CONFIG_DIR}" "${WATCHER_CONFIG_DIR}" "${HOME_DIR}/.agents/skills"
chmod 700 "${GEMINI_CONFIG_DIR}" "${TELEGRAM_CONFIG_DIR}" "${WATCHER_CONFIG_DIR}"

# 1. Auto-render MCP config from template + env vars
export UV_BIN="${UV_BIN:-/usr/local/bin/uv}"
export UVX_BIN="${UVX_BIN:-/usr/local/bin/uvx}"
export NPX_BIN="${NPX_BIN:-/usr/bin/npx}"
export WA_API_URL="${WA_API_URL:-http://whatsapp-bridge:8080/api}"
export WA_ENABLE_SEND="${WA_ENABLE_SEND:-false}"
export TELEGRAM_CONFIG_DIR
export SEND_CONFIRM_TTL_MINUTES="${SEND_CONFIRM_TTL_MINUTES:-10}"
export HOMELAB_DIR
if [[ -f "${HOMELAB_DIR}/config/mcp_config.template.json" ]]; then
  envsubst '${UV_BIN} ${UVX_BIN} ${NPX_BIN} ${HOMELAB_DIR} ${WA_DB_PATH} ${WA_API_URL} ${WA_ENABLE_SEND} ${TELEGRAM_CONFIG_DIR} ${SEND_CONFIRM_TTL_MINUTES} ${GOOGLE_OAUTH_CLIENT_ID} ${GOOGLE_OAUTH_CLIENT_SECRET}' \
    < "${HOMELAB_DIR}/config/mcp_config.template.json" \
    > "${GEMINI_CONFIG_DIR}/mcp_config.json"

  # Optionally inject brave-devtools MCP ONLY if BOTH ENABLE_BRAVE_MCP=true AND ALLOW_BRAVE_MCP=true
  # (paperstreet-cron and paperstreet-event-watcher set ALLOW_BRAVE_MCP=false for prompt-injection isolation)
  if [[ "${ENABLE_BRAVE_MCP:-false}" == "true" && "${ALLOW_BRAVE_MCP:-false}" == "true" ]]; then
    CHROME_MCP_BIN="$(command -v chrome-devtools-mcp || echo "${NPX_BIN}")"
    BRAVE_WRAPPER="${HOME}/.local/bin/paperstreet-brave-mcp"
    mkdir -p "${HOME}/.local/bin"
    cat > "${BRAVE_WRAPPER}" <<WRAP
#!/usr/bin/env bash
# Dynamically resolve 'brave' container IPv4 at launch so Chromium/Brave CDP
# accepts the Host header even after on-demand container restarts.
BRAVE_IP="\$(getent hosts brave 2>/dev/null | awk '{print \$1; exit}')"
URL="http://\${BRAVE_IP:-brave}:9223"
if [[ "${CHROME_MCP_BIN}" == *chrome-devtools-mcp ]]; then
  exec "${CHROME_MCP_BIN}" --browserUrl "\${URL}" "\$@"
else
  exec "${CHROME_MCP_BIN}" -y chrome-devtools-mcp@latest --browserUrl "\${URL}" "\$@"
fi
WRAP
    chmod +x "${BRAVE_WRAPPER}"
    python3 - "${GEMINI_CONFIG_DIR}/mcp_config.json" "${BRAVE_WRAPPER}" <<'PY'
import json, sys
path, wrapper_path = sys.argv[1], sys.argv[2]
cfg = json.load(open(path, "r", encoding="utf-8"))
cfg.setdefault("mcpServers", {})["brave-devtools"] = {
    "command": wrapper_path,
    "args": [],
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
  fi

  # Optionally inject Home Assistant native MCP ONLY if ALLOW_HA_MCP=true AND HA_URL/HA_TOKEN are set
  # (STRICTLY disabled on paperstreet-cron and paperstreet-event-watcher so untrusted emails/WhatsApp can NEVER touch HA)
  if [[ "${ALLOW_HA_MCP:-false}" == "true" && -n "${HA_URL:-}" && -n "${HA_TOKEN:-}" && "${HA_TOKEN}" != "CHANGE_ME" ]]; then
    HA_MCP_URL="${HA_URL%/}/api/mcp"
    python3 - "${GEMINI_CONFIG_DIR}/mcp_config.json" "${HA_MCP_URL}" "${HA_TOKEN}" <<'PY'
import json, sys
path, url, token = sys.argv[1], sys.argv[2], sys.argv[3]
cfg = json.load(open(path, "r", encoding="utf-8"))
cfg.setdefault("mcpServers", {})["home-assistant"] = {
    "url": url,
    "headers": {"Authorization": f"Bearer {token}"},
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
  fi

  # Optionally inject Interactive Brokers Hosted MCP (read-only) ONLY on trusted interactive services
  # (telegram-bridge, dashboard) when ALLOW_IBKR_MCP=true AND ./state/ibkr/tokens.json is mounted.
  IBKR_TOKEN_FILE="${IBKR_TOKEN_PATH:-${HOME_DIR}/.config/paperstreet-ibkr/tokens.json}"
  if [[ "${ALLOW_IBKR_MCP:-false}" == "true" && -f "${IBKR_TOKEN_FILE}" ]]; then
    python3 - "${GEMINI_CONFIG_DIR}/mcp_config.json" "${HOMELAB_DIR}/scripts/ibkr_mcp_bridge.py" "${IBKR_TOKEN_FILE}" <<'PY'
import json, sys
path, script_path, token_file = sys.argv[1], sys.argv[2], sys.argv[3]
cfg = json.load(open(path, "r", encoding="utf-8"))
cfg.setdefault("mcpServers", {})["ibkr"] = {
    "command": "python3",
    "args": [script_path],
    "env": {"IBKR_TOKEN_PATH": token_file},
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
  fi
  # Inject read-only SearXNG web_search / web_fetch MCP when paperstreet-searxng-mcp is installed
  SEARXNG_MCP_BIN="$(command -v paperstreet-searxng-mcp || true)"
  if [[ "${ALLOW_SEARXNG_MCP:-true}" == "true" && -n "${SEARXNG_MCP_BIN}" ]]; then
    python3 - "${GEMINI_CONFIG_DIR}/mcp_config.json" "${SEARXNG_MCP_BIN}" "${SEARXNG_URL:-http://searxng:8080}" <<'PY'
import json, sys
path, bin_path, sx_url = sys.argv[1], sys.argv[2], sys.argv[3]
cfg = json.load(open(path, "r", encoding="utf-8"))
cfg.setdefault("mcpServers", {})["searxng"] = {
    "command": bin_path,
    "args": [],
    "env": {"SEARXNG_URL": sx_url},
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
  fi
  # Inject DM-only Telegram User MCP (write tool tg_send_message ONLY if TG_USER_ENABLE_SEND=true)
  TG_USER_MCP_SCRIPT="${HOMELAB_DIR}/scripts/telegram_user_mcp.py"
  if [[ "${ALLOW_TG_USER_MCP:-true}" == "true" && -f "${TG_USER_MCP_SCRIPT}" ]]; then
    python3 - "${GEMINI_CONFIG_DIR}/mcp_config.json" "${TG_USER_MCP_SCRIPT}" "${TG_USER_DB_PATH:-/home/paperstreet/tg-user-store/messages.db}" "${TG_USER_API_URL:-http://telegram-user-bridge:8085/api}" "${TG_USER_ENABLE_SEND:-false}" "${TELEGRAM_CONFIG_DIR}" "${SEND_CONFIRM_TTL_MINUTES:-10}" <<'PY'
import json, sys
path, script_path, db_path, api_url, enable_send, tg_cfg_dir, ttl_min = sys.argv[1:8]
cfg = json.load(open(path, "r", encoding="utf-8"))
cfg.setdefault("mcpServers", {})["telegram-user"] = {
    "command": "python3",
    "args": [script_path],
    "env": {
        "TG_USER_DB_PATH": db_path,
        "TG_USER_API_URL": api_url,
        "TG_USER_ENABLE_SEND": enable_send,
        "TELEGRAM_CONFIG_DIR": tg_cfg_dir,
        "SEND_CONFIRM_TTL_MINUTES": ttl_min,
    },
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
  fi
  chmod 600 "${GEMINI_CONFIG_DIR}/mcp_config.json"
fi

# 2. Auto-render Telegram config from .env (no manual config.json needed)
if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && "${TELEGRAM_BOT_TOKEN}" != "CHANGE_ME" ]]; then
  cat > "${TELEGRAM_CONFIG_DIR}/config.json" <<JSON
{
  "bot_token": "${TELEGRAM_BOT_TOKEN}",
  "allowed_chat_id": ${TELEGRAM_ALLOWED_CHAT_ID:-0},
  "model": "${AGY_CRON_MODEL:-}"
}
JSON
  chmod 600 "${TELEGRAM_CONFIG_DIR}/config.json"
fi

# 3. Auto-link personal skills from private knowledge-wiki repo (if present)
if [[ -d "${WIKI_DIR}/skills" ]]; then
  for skill in "${WIKI_DIR}"/skills/*; do
    [[ -d "${skill}" ]] || continue
    ln -sfn "${skill}" "${HOME_DIR}/.agents/skills/$(basename "${skill}")"
  done
fi

# 4. Tee container logs to /home/paperstreet/state-logs/<SERVICE_NAME>.log for the Web Dashboard
if [[ -n "${SERVICE_NAME:-}" && -d "${HOME_DIR}/state-logs" ]]; then
  LOG_FILE="${HOME_DIR}/state-logs/${SERVICE_NAME}.log"
  # Keep log file bounded on restart (~200KB max)
  if [[ -f "${LOG_FILE}" ]] && [[ $(wc -c < "${LOG_FILE}") -gt 204800 ]]; then
    tail -n 300 "${LOG_FILE}" > "${LOG_FILE}.tmp" && mv "${LOG_FILE}.tmp" "${LOG_FILE}"
  fi
  exec > >(tee -a "${LOG_FILE}") 2>&1
fi

# 5. Strip provisioning-only secrets from environment before exec'ing long-lived services
unset TELEGRAM_BOT_TOKEN TG_API_HASH TG_API_ID GOOGLE_OAUTH_CLIENT_SECRET

exec "$@"
