#!/bin/sh
# Rebuilds every hash-pinned Python lock from its input (a requirements.in, or pyproject.toml).
#
#   sh scripts/lock-python.sh                                  keep the versions there are; add or drop what an input changed
#   sh scripts/lock-python.sh --upgrade-package NAME           move one package, in every lock that has it
#   sh scripts/lock-python.sh --upgrade-package NAME==VERSION  move it to that version
#   sh scripts/lock-python.sh --upgrade                        move everything
#
# Any other argument is passed to `uv pip compile` as well. Behind a proxy that replaces certificates,
# set UV_NATIVE_TLS=1.
set -eu

if ! command -v uv >/dev/null 2>&1; then
    echo "uv is not installed (https://docs.astral.sh/uv/)" >&2
    exit 2
fi
root=$(cd "$(dirname "$0")/.." && pwd)

# lock <folder> <arguments of uv pip compile> [extra arguments]
# The header of the lock records the command without the extra arguments, so it can be run again as written.
lock() {
    folder=$1
    command=$2
    shift 2
    echo "== $folder: $command"
    # shellcheck disable=SC2086  # the command is split into its arguments on purpose
    (cd "$root/$folder" && UV_CUSTOM_COMPILE_COMMAND="uv pip compile $command" uv pip compile $command --quiet "$@")
}

# The orchestrator: what the image installs, and what CI installs.
lock orchestrator-service "--generate-hashes pyproject.toml -o requirements.txt" "$@"
lock orchestrator-service "--generate-hashes --extra dev pyproject.toml -o requirements-dev.txt" "$@"

# The helpers. --python-version is the Python that installs the lock; --universal makes the result the
# same whatever machine runs this, with a marker on what only one platform needs.
lock e2e/init "--generate-hashes --universal --python-version 3.14 requirements.in -o requirements.txt" "$@"
lock demo/seed "--generate-hashes --universal --python-version 3.14 requirements.in -o requirements.txt" "$@"
lock docs "--generate-hashes --universal --python-version 3.12 requirements.in -o requirements.txt" "$@"
