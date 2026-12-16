#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
if [ -f "${PROJECT_DIR}/config.local/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${PROJECT_DIR}/config.local/.env"
  set +a
fi
: "${TELEGRAM_BOT_TOKEN:?TELEGRAM_BOT_TOKEN is required}"
: "${TELEGRAM_CHANNEL_ID:?TELEGRAM_CHANNEL_ID is required}"
curl --fail --silent --show-error --max-time 15 \
  --data-urlencode "chat_id=${TELEGRAM_CHANNEL_ID}" \
  --data-urlencode "text=❌ Knowledge Factory: ${1:-unknown error}" \
  "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" >/dev/null
