#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_dir="$(cd "${script_dir}/.." && pwd)"
data_home="${KNOWLEDGE_FACTORY_HOME:-${project_dir}}"
backup_root="${BACKUP_ROOT:-${data_home}/backups}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"

umask 077
mkdir -p "${backup_root}"
exec "${KF_BIN:-${project_dir}/.venv/bin/kf}" backup \
  --database "${data_home}/data/state/queue.sqlite3" "${backup_root}/queue-${stamp}"
