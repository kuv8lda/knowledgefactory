# Run inside the isolated container on stdin.
set -eu
cd /sys/fs/cgroup
read -r quota period <cpu.max
cat cpu.max memory.max memory.swap.max
cat /proc/swaps
ls /sys/class/net
test "$quota" = "$period"
test "$(cat memory.max)" = 2147483648
test "$(cat memory.swap.max)" = 4294967296
test "$(ls /sys/class/net)" = lo
# /proc/swaps reports usable KiB, excluding a header page per swap area.
awk 'NR > 1 { total += $3 + 4 } END { exit (total < 4194304) }' /proc/swaps
