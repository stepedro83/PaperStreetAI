#!/usr/bin/env bash
# Interactive one-time setup for paperstreet-telegram-user-bridge (DM-only MTProto via Telethon).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${REPO_DIR}/.env"

cd "${REPO_DIR}"
mkdir -p "${REPO_DIR}/state/telegram-user" "${REPO_DIR}/state/telegram-user-session"
chmod 700 "${REPO_DIR}/state/telegram-user" "${REPO_DIR}/state/telegram-user-session"

echo "=== PaperStreetAI — Telegram User Bridge (DM-Only) Setup ==="
echo "Get your free api_id & api_hash at: https://my.telegram.org/apps"
echo ""

CUR_ID="$(grep -E '^TG_API_ID=' "${ENV_FILE}" 2>/dev/null | cut -d= -f2- || true)"
CUR_HASH="$(grep -E '^TG_API_HASH=' "${ENV_FILE}" 2>/dev/null | cut -d= -f2- || true)"

if [[ -z "${CUR_ID}" || -z "${CUR_HASH}" ]]; then
  read -r -p "TG_API_ID: " TG_API_ID
  read -r -s -p "TG_API_HASH: " TG_API_HASH
  echo ""
  read -r -p "Trusted peers for optional AI replies (comma-separated @username/phone/id, or Enter for /ai-only): " TG_TRUSTED
  {
    echo ""
    echo "# Telegram User Bridge (DM-only MTProto)"
    echo "TG_API_ID=${TG_API_ID}"
    echo "TG_API_HASH=${TG_API_HASH}"
    echo "TG_USER_ENABLE_SEND=true"
    echo "TG_USER_TRUSTED_PEERS=${TG_TRUSTED}"
  } >> "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Saved TG_API_ID / TG_API_HASH to .env (chmod 600)."
else
  echo "Found existing TG_API_ID / TG_API_HASH in .env."
fi

echo ""
echo "Starting interactive MTProto login (phone + Telegram code + optional 2FA)..."
docker compose --profile telegram-user run --rm -it telegram-user-bridge python3 /app/bridge.py --login

echo ""
echo "Restarting telegram-user-bridge + runtime services..."
docker compose --profile telegram-user --profile telegram --profile watcher up -d telegram-user-bridge dashboard telegram-bridge event-watcher cron
sleep 4
docker exec paperstreet-dashboard python3 -c "import urllib.request; print(urllib.request.urlopen('http://telegram-user-bridge:8085/api/health', timeout=5).read().decode())"
