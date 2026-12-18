#!/usr/bin/env bash
set -euo pipefail

image="${KF_TEST_IMAGE:-kf-personal-1:local}"
run() {
  docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none "${image}" "$@"
}

docker image inspect "${image}" --format '{{.Id}}'
status=0
run sh -ec '
  read -r quota period </sys/fs/cgroup/cpu.max
  cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max
  cat /proc/swaps
  ls /sys/class/net
  test "${quota}" = "${period}"
  test "$(cat /sys/fs/cgroup/memory.max)" = 2147483648
  test "$(cat /sys/fs/cgroup/memory.swap.max)" = 4294967296
  test "$(ls /sys/class/net)" = lo
  test "$(wc -l </proc/swaps)" -gt 1
' || status=1
run python -m pytest -q || status=1
run ruff check src tests || status=1
run ruff format --check src tests || status=1
run mypy src || status=1

# Smoke-test the installed wheel without a source tree on sys.path or a writable root.
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none \
  --read-only --user 65534:65534 --cap-drop=ALL --security-opt=no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 -i "${image}" python -I - \
  < "${script_dir}/check_vps_stage.py" || status=1
exit "${status}"
