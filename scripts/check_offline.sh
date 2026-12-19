#!/usr/bin/env bash
set -euo pipefail

image="${KF_TEST_IMAGE:-kf-personal-1:local}"
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
run() {
  local rc=0
  printf 'start=%s command=%s\n' "$(date -u +%FT%TZ)" "$*"
  docker run -i --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none "${image}" "$@" || rc=$?
  printf 'end=%s exit=%d\n' "$(date -u +%FT%TZ)" "$rc"
  return "$rc"
}

docker image inspect "${image}" --format '{{.Id}}'
status=0
run sh -e < "$script_dir/check_limits.sh" || status=1
run python -m pytest -q || status=1
run ruff check src tests || status=1
run ruff format --check src tests || status=1
run mypy src || status=1

# Smoke-test the installed wheel without a source tree on sys.path or a writable root.
printf 'smoke_start=%s\n' "$(date -u +%FT%TZ)"
smoke=0
docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none \
  --read-only --user 65534:65534 --cap-drop=ALL --security-opt=no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 -i "${image}" python -I - \
  < "${script_dir}/check_vps_stage.py" || smoke=$?
printf 'smoke_end=%s exit=%d\n' "$(date -u +%FT%TZ)" "$smoke"
if (( smoke != 0 )); then status=1; fi
exit "${status}"
