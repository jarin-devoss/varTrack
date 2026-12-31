# Contributing

## Python dependencies

Each Python lock in the repository is compiled from an input, and is never edited by hand:

| Lock | Input | Installed by |
|---|---|---|
| `orchestrator-service/requirements.txt`, `requirements-dev.txt` | `orchestrator-service/pyproject.toml` | the orchestrator image; CI |
| `e2e/init/requirements.txt` | `e2e/init/requirements.in` | the e2e's seed image |
| `demo/seed/requirements.txt` | `demo/seed/requirements.in` | the demo's seed image |
| `docs/requirements.txt` | `docs/requirements.in` | the documentation jobs |

Change the input, then rebuild the locks with [uv](https://docs.astral.sh/uv/):

```sh
sh scripts/lock-python.sh
```

Versions already in a lock stay as they are. `sh scripts/lock-python.sh --upgrade-package NAME` moves one package.

## Dependency updates

Dependabot's grouped pull requests are merged each week, once CI is green. One that fails is fixed that week, not
left open: an update that is not merged keeps every fix in it from shipping.

A Go group that fails only on `go.sum` ("Tidy") is fixed with `sh scripts/go-tidy.sh` and a commit on the same pull
request: Dependabot tidies each directory alone, and the gateway and the watcher read `libs/go` through a `replace`.

## The Go version

The images name it, in the tag of the golang image in their Dockerfiles, and nothing else does: CI's `govulncheck`
and the release read it from there (`sh scripts/go-version.sh`). Move all the Dockerfiles together.

## Before a push

`sh scripts/check-before-push.sh` runs, on what is committed, the checks CI runs that compare a generated or
locked file with its source, and then the first tests.

## Reporting a vulnerability

Privately, as [`SECURITY.md`](SECURITY.md) says.
