#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_HOME="$(basename "${PROJECT_DIR}")"
BACKUP_ROOT="${BACKUP_ROOT:-${PROJECT_DIR}/backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="${BACKUP_ROOT}/${PROJECT_HOME}-${STAMP}.tar.gz"

mkdir -p "${BACKUP_ROOT}"

tar -czf "${OUT}" \
  -C "${PROJECT_DIR}" \
  "data/digests" \
  "data/state" \
  "config.local"

chmod 600 "${OUT}"

echo "Backup created: ${OUT}"
echo "Size: $(du -h "${OUT}" | cut -f1)"
echo "Permissions: $(stat -c '%a' "${OUT}")"
