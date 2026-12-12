#!/bin/sh
# Says whether a scan may fail this run. Outside a pull request: always. On a pull request: only when it
# changes one of the paths given, which are what the scan reads, so that a vulnerability published since the
# last change to them does not fail a pull request that has nothing to do with it. main's own runs still do.
#
#   sh scripts/scan-gate.sh <git pathspec>...
#
# Reads GITHUB_EVENT_NAME and GITHUB_BASE_REF as GitHub sets them; needs the history (fetch-depth: 0).
# Writes gate=true or gate=false to GITHUB_OUTPUT. A diff that cannot be read fails the step.
set -eu

[ $# -gt 0 ] || { echo "usage: sh scripts/scan-gate.sh <pathspec>..." >&2; exit 2; }

gate=true
if [ "${GITHUB_EVENT_NAME:-}" = pull_request ]; then
    changed=$(git diff --name-only "origin/${GITHUB_BASE_REF}...HEAD" -- "$@")
    if [ -z "$changed" ]; then
        gate=false
        echo "This pull request changes nothing the scan reads: findings are reported, not failed."
    else
        echo "This pull request changes what the scan reads:"
        echo "$changed"
    fi
fi
echo "gate=$gate"
echo "gate=$gate" >> "${GITHUB_OUTPUT:-/dev/null}"
