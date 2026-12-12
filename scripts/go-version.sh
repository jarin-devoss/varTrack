#!/bin/sh
# Prints the Go version the images are built with: the tag of the golang image in the Dockerfiles, the one place it
# is written. CI scans with this version and the release builds with it, so what is checked is what ships.
#
#   sh scripts/go-version.sh
#
# Fails when a golang image is named without a patch version, or when two Dockerfiles name different ones.
# On GitHub it also writes version=<x.y.z> to GITHUB_OUTPUT.
set -eu

cd "$(dirname "$0")/.."

froms=$(git grep -E '^FROM +(--platform=[^ ]+ +)?golang:' -- '*Dockerfile*') || {
    echo "no Dockerfile builds from a golang image" >&2
    exit 1
}

version=$(printf '%s\n' "$froms" | awk '
    {
        file = $0; sub(/:.*/, "", file)
        tag = $0; sub(/.*golang:/, "", tag); sub(/[-@ \r].*/, "", tag)
        if (tag !~ /^[0-9]+\.[0-9]+\.[0-9]+$/) {
            printf "%s: golang:%s names no patch version\n", file, tag > "/dev/stderr"
            bad = 1
        } else if (version == "") {
            version = tag; first = file
        } else if (tag != version) {
            printf "%s builds with Go %s, %s with Go %s\n", file, tag, first, version > "/dev/stderr"
            bad = 1
        }
    }
    END { if (bad) exit 1; print version }
')

echo "$version"
echo "version=$version" >> "${GITHUB_OUTPUT:-/dev/null}"
