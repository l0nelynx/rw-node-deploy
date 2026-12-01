# Run inside a disposable, network-isolated image, with the rendered run file
# as $1. No production mounts or node secrets are passed to this container.
set -eu
export PATH="/command:$PATH" S6_KEEP_ENV=1 LC_ALL=C
services=/etc/s6-overlay/s6-rc.d
logs=/var/log/xray
test "$(id -u):$(id -g)" = 0:0
test -x /command/s6-log
test -x /command/with-contenv
for program in xlogs gzip nice execlineb; do command -v "$program" >/dev/null; done
grep -Fq "$logs/current" "$(command -v xlogs)"
test "$(cat "$services/xray-log/consumer-for")" = xray
grep -Fq 'exec 2>&1' "$services/xray/run"
grep -Fxq 'exec /command/s6-log -b n0 s10485760 /var/log/xray' "$services/xray-log/run"

work=$(mktemp -d)
cd "$work"
printf '%s\n' "$1" > run
chmod 755 run
# Exercise the same pipe lifecycle as the supervised Xray producer.
echo 'Checking logger startup and shutdown' >&2
printf '%s\n' 'synthetic startup' | ./run
grep -Fxq 'synthetic startup' "$logs/current"
awk 'BEGIN { for (i=1; i<=12000; i++) printf "synthetic connection %06d %06d\n", i, i*19 }' > input
for policy in sequence count bytes; do
    case "$policy" in
        sequence) n=100; budget=1000000 ;;
        count) n=2; budget=1000000 ;;
        bytes) n=100; budget=35000 ;;
    esac
    mkdir "$policy"
    sed -E -e "s/^    n[0-9]+/    n$n/" -e 's/^    s[0-9]+/    s32768/' \
        -e "s/^    S[0-9]+/    S$budget/" -e "s|$logs$|$work/$policy|" run > test-run
    chmod 755 test-run
    echo "Checking rotation policy: $policy" >&2
    cat input | ./test-run
    set -- "$policy"/@*.s
    test -f "$1"
    gzip -t "$@"
    gzip -dc "$@" > retained
    cat "$policy/current" >> retained
    case "$policy" in
        sequence)
            full_count=$#
            awk '$3 + 0 != NR {printf "Xray rotation mismatch: expected record %d, got %s\n", NR, $3; exit 1}' retained >&2
            cmp input retained >&2
            ;;
        count) test "$#" -eq 2 && test "$#" -lt "$full_count" || exit 1 ;;
        bytes)
            test "$#" -lt "$full_count"
            test "$(wc -c < retained)" -lt "$(wc -c < input)"
            test "$(stat -c %s "$@" | awk '{s+=$1} END {print s}')" -le "$budget"
            ;;
    esac
    tail -n "$(wc -l < retained)" input > expected
    cmp retained expected
done
