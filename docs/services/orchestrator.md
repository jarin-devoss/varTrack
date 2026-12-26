# orchestrator-service

The orchestrator-service runs the ETL pipeline. It receives webhook events from the gateway via gRPC, fetches the changed file from Git, parses and validates it, then writes the config values to every configured sink.

---

## What it does

```
gateway (gRPC) → Celery task → fetch Git → parse → flatten → validate CUE → write sinks
```

Three stages:

1. **Payload** — resolve rule, platform, and target environment
2. **ETL** — fetch from Git, parse, flatten to `key: value` map, validate against CUE schema
3. **Sync** — write to sinks, prune stale keys, rollback on failure

---

## Running

```bash
cd orchestrator-service
pip install -e .

# API + gRPC server (api.processes of config.cue, or VARTRACK_API_PROCESSES, says how many HTTP processes)
python -m app.api

# Celery worker (separate terminal)
python -m app.worker

# The scheduler, one per deployment (separate terminal)
python -m app.scheduler
```

`python -m app.worker` serves the `webhooks`, `sync` and `schema` queues. How many syncs it runs at once is `workers.concurrency` in `config.cue` (default 4); `VARTRACK_WORKER_CONCURRENCY` or `--concurrency 8` gives this machine another number. See [`workers`](../configuration/bundle.md#workers).

### With Docker

```bash
# API server
docker run \
  -p 8000:8000 \
  -p 50051:50051 \
  -e CONFIG_PATH=/config.cue \
  -v ./config.cue:/config.cue:ro \
  jarin-devoss/orchestrator-service:latest

# Celery worker
docker run \
  -e CONFIG_PATH=/config.cue \
  -v ./config.cue:/config.cue:ro \
  jarin-devoss/orchestrator-service:latest \
  python -m app.worker

# The scheduler: one container, it needs no port
docker run \
  -e CONFIG_PATH=/config.cue \
  -v ./config.cue:/config.cue:ro \
  jarin-devoss/orchestrator-service:latest \
  python -m app.scheduler
```

---

## The scheduler and the Git poll

A push reaches varTrack as a webhook, and a webhook can be lost: the Git server gave up, the gateway was down, the message
was dropped. Nothing else says the branch moved, so the sink would stay behind until the next push. The **Git poll** finds
these pushes. Every `GIT_POLL_INTERVAL` (default `3m`) it asks each repository for its branch heads, compares them with
the commit varTrack last wrote, and syncs a branch that moved as its push would have.

**The scheduler** (`python -m app.scheduler`) only queues the pass; a worker runs it, and the syncs it finds run on the
`webhooks` queue like any other push. Run one. It is its own process because workers are scaled, and each would schedule
passes of its own. A second scheduler does no harm, since one pass runs an interval however many ask, and each logs that
it sees the other. The compose files start it. `GIT_POLL_INTERVAL=0` turns the poll off; `90s`, `3m`, `1h` or a number
of seconds set it.

**What a pass looks at** is what was written before:

- every environment that a sync has written, of every rule that is not suspended
- the branches that feed it, as `config.cue` and the tenant's `bundle.json` map them; a branch that only a repository's
  own `vartrack.json` maps is not polled
- where two branches feed one environment, only the one it was last written from, so the poll never puts one branch's
  content over the other's
- not tags or pull requests, and not a deleted branch: what it wrote stays
- not a branch or environment never synced: its first sync still needs a push or the web UI's *Sync*

One `git ls-remote` per repository and credential answers for all its branches; nothing is fetched unless a branch moved.
The sync it queues is checked like a push (the repository and tenant the rule allows, `suspend`, the schema), shows in
the web UI as **Git poll** with a **Push found** event, and counts in `orch_git_poll_behind_total`.

**What it does not sync again.** A head being synced, or already synced, is left alone. So is one that failed for a
reason another try will not change, such as a file that does not parse or fails its schema, or a sink that refuses it:
it is tried again with the next commit, or once the rule or the schemas change. A passing failure (a sink or the Git
server not reached, a lock, a slot that never came) is tried again on the next pass. A sync queued and never finished is
tried again after 15 minutes, or three intervals if that is longer.

**The poll is not drift detection.** It finds commits, not values changed in the sink by hand; the
[watcher](watcher.md) finds those, on rules with `self_heal`.

**When it stops.** The orchestrator's `/health/readiness` lists `scheduler` under `degraded` once no pass has run for
three intervals (`no Git poll for 9 min`). It stays ready, since pushes still sync. The metrics and an alert are in
[Monitoring](../operations/monitoring.md).

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `APP_ENV` | `development` | `production` enforces mTLS |
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` | Celery broker |
| `CONFIG_PATH` | `config.cue` | CUE bundle path |
| `GIT_CACHE_DIR` | `/tmp/vt_gitcache` | Directory of the bare Git mirrors, one per repository. Give the API and every worker the same directory (a shared volume) to clone once per host |
| `GIT_CACHE_MAX_ENTRIES` | `20` | Mirrors kept; past that the least recently used are removed, never one in use |
| `SCHEMA_CACHE_DIR` | `/tmp/schema_registry` | CUE schema clone directory |
| `ORCHESTRATOR_HTTP_ADDR` | `0.0.0.0:8000` | HTTP listen address (formerly `ORCHESTRATOR_ADDR`, still read for one release) |
| `GRPC_PORT` | `50051` | gRPC listen port |
| `GIT_POLL_INTERVAL` | `3m` | Scheduler only: how often the [Git poll](#the-scheduler-and-the-git-poll) runs; `0` is off |
| `UI_DEFAULT_TENANT` | `default` | Tenant the web UI reads when no tenant is registered at all |
| `UI_COMPARE_TTL_SECONDS` | `10` | How long a sink comparison is answered as is before it is refreshed in the background |
| `UI_AUTH_PLATFORMS` | — | Web UI sign-in when the bundle has no `ui.auth` block; see [Web UI sign-in](../configuration/auth.md#web-ui-sign-in-with-your-git-platform) |

Every variable, with the observability ones, is in [Environment variables](../reference/environment-variables.md).

---

## API

### HTTP (port 8000)

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/webhooks/{rule}` | Ingest webhook, enqueue ETL task |
| `POST` | `/v1/webhooks/{rule}/dry-run` | Simulate without writing |
| `GET` | `/v1/tasks/{task_id}` | Poll task status |
| `GET` | `/v1/health` | Liveness probe |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/docs` | OpenAPI / Swagger UI |

### Web UI read API (port 8000)

The web UI reads everything it shows from these endpoints. They cover every registered tenant at once and answer with what the viewer's Git permissions allow (see [Tenants are shown, not chosen](../configuration/auth.md#tenants-are-shown-not-chosen)); `?tenant=` or the `X-Tenant-ID` header narrows an answer to one tenant. A rule endpoint without `?tenant=` takes the only visible tenant that has the rule, and answers `409` when several do.

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/ui/rules` | Every visible rule, of every tenant, with one target per synced environment; `hidden` counts rules on platforms the user has not connected |
| `GET` | `/v1/ui/rules/{platform}/{name}` | One rule |
| `GET` | `/v1/ui/rules/{platform}/{name}/targets/{env}/keys` | Desired value (Git) and current value (sink) of every key |
| `GET` | `/v1/ui/rules/{platform}/{name}/targets/{env}/compare?with_target={env}` | The objects one environment's database holds that another's does not |
| `POST` | `/v1/ui/rules/{platform}/{name}/sync` | Re-sync environments from the branch head in Git — body `{"envs": [], "dryRun": false, "prune": false}` |
| `GET` | `/v1/ui/events?rule=&limit=` | Pushes, syncs, drift and heals, newest first |
| `GET` | `/v1/ui/tasks?rule=&limit=` | Sync tasks, newest first |
| `GET` | `/v1/ui/tasks/{task_id}` | One task with its per-file results |
| `GET` | `/v1/ui/bundle` | Platforms and datasources, without credentials; `tenants` lists the visible tenants and each datasource names its rules as `{tenant, name}` |

Every sync records the desired state it wrote (secret values only as a digest), its task and its events in Redis next to the Celery broker. Reading a rule compares that desired state with the values read back from the sink, so drift shows key by key even for rules without `self_heal`.

A task as the UI shows it from `GET /v1/ui/tasks/{task_id}` — its pipeline stages and per-file results:

![Task page: a Git push to develop synced 19 keys to MongoDB](../assets/screenshots/task.png)

Pages never wait on a sink they have read before. Each comparison is cached: for `UI_COMPARE_TTL_SECONDS` (default 10) it is answered as is, and after that it is still answered at once while the sink is read again in the background — every target shows when it was last checked. The API reads every sink once at startup, and the schema registry's periodic `git fetch` also runs behind requests. Only an environment not read since its last sync is read while the request waits.

With sign-in set up (the bundle's `ui.auth` block), every `/v1/ui/*` endpoint needs a signed-in session and answers only with the rules, environments, tasks and events the user's Git platforms let them see — each rule on its own platform; syncing needs write access to the rule's repository. Sign-in lives under `/v1/auth`:

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/auth/session` | Is sign-in on, on which platforms, and who is signed in where |
| `GET` | `/v1/auth/login?platform=&return_to=` | Start signing in (or connect another platform): redirects to the platform |
| `GET` | `/v1/auth/callback` | The platform returns here |
| `POST` | `/v1/auth/logout` | End the session on every platform |

### gRPC (port 50051)

| RPC | Called by | Description |
|---|---|---|
| `ProcessPush` | gateway-service | A push that names a platform and no rule: enqueue one ETL task for every rule of the platform that reads the pushed repository, for the tenant that owns it |
| `CheckRule` | watcher-service | Does the rule's datasource still match Git? `in_sync`, `drifted`, `syncing` or `unknown`, per environment |
| `SyncRule` | watcher-service | Re-sync one rule from Git on drift (self-heal) |
| `CLIService.SyncFile` | gateway-service | `vt sync`: run a file's content through the pipeline for the rule of its datasource |
| `CLIService.ValidateFile` | gateway-service | `vt validate`: parse and check a file against the tenant's schema |
| `CLIService.ValidateConfig` | gateway-service | `vt validate-config`: check a `vartrack.json` or `bundle.json` the way a sync would read it |
| `CLIService.GetTask`, `ListTasks` | gateway-service | `vt task`: a CLI sync task, recent CLI tasks |

The gateway calls `CLIService` only after a request passed its [Git permission and OPA checks](../configuration/auth.md), and names the caller (`login@platform`) in the `x-cli-user` metadata; the task records it. A CLI sync belongs to the rule for its datasource: in the web UI it shows under that rule, marked **CLI**.
