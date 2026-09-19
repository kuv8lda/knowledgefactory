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

export KNOWLEDGE_FACTORY_HOME="${KNOWLEDGE_FACTORY_HOME:-${PROJECT_DIR}}"

if command -v uv >/dev/null 2>&1; then
  cd "${PROJECT_DIR}"
  exec uv run kf run "$@"
elif [ -f "${PROJECT_DIR}/.venv/bin/python" ]; then
  exec "${PROJECT_DIR}/.venv/bin/python" -m knowledge_factory run "$@"
else
  exec python3 -m knowledge_factory run "$@"
fi
