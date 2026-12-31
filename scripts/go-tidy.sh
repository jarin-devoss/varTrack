#!/bin/sh
# Tidy every Go module, in the order that works: libs/go first, then the modules that read it through a replace (the
# gateway, the watcher), then the rest. A module takes the newest version any module it requires asks for, so
# tidying the gateway before libs/go moved can leave its go.sum one version behind; this is the failure of a Dependabot
# pull request that moves libs/go and the gateway together, and CI's "Tidy" step names it.
#
#   sh scripts/go-tidy.sh
#
# It prints the files it changed. Commit them to the pull request.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)

if ! command -v go >/dev/null 2>&1; then
    echo "go is not installed: https://go.dev/dl" >&2
    exit 2
fi

for dir in libs/go gateway-service watcher-service cli tools/cue; do
    echo "== go mod tidy in $dir"
    (cd "$root/$dir" && go mod tidy)
done

echo "== changed"
git -C "$root" status --short -- '*/go.mod' '*/go.sum' 'libs/go/go.mod' 'libs/go/go.sum'
