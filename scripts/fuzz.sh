#!/bin/sh
# Fuzzes one target for a while; run it from the module's folder.
#
#   sh scripts/fuzz.sh <target> <package>          (FUZZTIME=30s by default)
#
# Go can report "context deadline exceeded" and fail when -fuzztime ends while a worker is still busy, having
# found nothing. A real failure writes the input it failed on under testdata/fuzz/<target>/ and always fails here.
# A run that ends with the deadline alone and no input is run once more, and fails if it ends so again: an input
# that never returns would look the same, so it is not passed over.
set -eu

target=$1
package=$2
corpus="$package/testdata/fuzz/$target"
log=$(mktemp)
trap 'rm -f "$log"' EXIT

inputs() { find "$corpus" -type f 2>/dev/null | wc -l; }

# The whole report of the failed target is the one line about the deadline.
only_the_deadline() {
    awk -v target="$target" '
        $1 == "---" && $2 == "FAIL:" && $3 == target { inside = 1; next }
        inside && /^FAIL/ { inside = 0 }
        inside { lines++; if ($0 != "    context deadline exceeded") other++ }
        END { exit !(lines == 1 && other == 0) }
    ' "$log"
}

for attempt in 1 2; do
    before=$(inputs)
    rc=0
    go test -run '^$' -fuzz "^$target\$" -fuzztime "${FUZZTIME:-30s}" -fuzzminimizetime 5s "$package" >"$log" 2>&1 || rc=$?
    cat "$log"
    [ "$rc" -eq 0 ] && exit 0
    if [ "$(inputs)" -ne "$before" ] || ! only_the_deadline; then
        exit "$rc"
    fi
    if [ "$attempt" -eq 1 ]; then
        echo "::warning::$target ended on its time limit with no failing input; running it once more"
    fi
done
echo "$target ended on its time limit twice with no failing input: an input that does not return?" >&2
exit "$rc"
