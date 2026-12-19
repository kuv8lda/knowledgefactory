#!/usr/bin/env bash
# Read-only sampler for the single, already running F01 staging container.
set -euo pipefail
umask 077
: "${LAB:?staging directory required}" "${NAME:?container name required}"
image=$(cat "$LAB/image.id")
test "$(cat "$LAB/acceptance")" = "$image"
revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
[[ "$revision" =~ ^[0-9a-f]{40}$ && "$revision" = "$(cat "$LAB/revision")" ]]
id=$(docker inspect --type container --format '{{.Id}}' "$NAME")
identity() {
  docker inspect --type container --format '{{.Image}} {{.State.Running}} {{.State.OOMKilled}} {{.HostConfig.NetworkMode}} {{.State.StartedAt}} {{.RestartCount}}' "$id"
}
initial=$(identity)
[[ "$initial" = "$image true false none "* ]]
out=$(mktemp -d "$LAB/observation.XXXXXXXX")
echo "$out"
printf 'revision=%s container=%s identity=%s\n' "$revision" "$id" "$initial" > "$out/resources.log"
printf 'utc\tminutes\tcategory\tresult\n' > "$out/interventions.tsv"
exec >> "$out/resources.log" 2>&1
trap 'printf "interrupted=%s exit=%d\n" "$(date -u +%FT%TZ)" "$?"' EXIT
start=$SECONDS
while :; do
  printf 'sample=%s elapsed_s=%s\n' "$(date -u +%FT%TZ)" "$((SECONDS - start))"
  test "$(identity)" = "$initial"
  docker exec -i "$id" sh -e < "$LAB/src/scripts/check_limits.sh"
  docker exec "$id" sh -ec '
    cd /sys/fs/cgroup
    for n in cpu.stat memory.current memory.peak memory.events memory.swap.current; do
      echo "$n"; cat "$n"
    done
    awk "/^VmRSS:/ {rss+=\$2} END {print \"rss_sum_kib\",rss}" /proc/[0-9]*/status
    awk "/^oom_kill / && \$2 != 0 {exit 1}" memory.events
    df -Pk /kf
  '
  du -sk "$LAB/instance"
  test "$(identity)" = "$initial"
  if (( SECONDS - start >= 86400 )); then break; fi
  sleep 300
done
printf 'completed=%s\n' "$(date -u +%FT%TZ)"
trap - EXIT
