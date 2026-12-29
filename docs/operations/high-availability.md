# High availability and scaling

Every varTrack service can run as several replicas. This page says what each one shares,
what has to be shared for replicas to work together, and what one replica does alone.

| Service | Replicas | They share | Set |
|---|---|---|---|
| gateway | any number, behind a load balancer | the webhook replay store | `gateway_nonce_datasource` in `config.cue` |
| orchestrator API | any number | Redis (broker, sync ledger), the Git and schema caches | `CELERY_BROKER_URL`, shared `GIT_CACHE_DIR` and `SCHEMA_CACHE_DIR` volumes |
| orchestrator workers | any number; more workers sync more targets at once | the same | the same, `workers.concurrency` in `config.cue` per worker, and how many containers (below) |
| scheduler | one | Redis (broker) | `CELERY_BROKER_URL` |
| watcher | any number; one leads, the others wait | a lock | `watcher_leader_election_datasource` in `config.cue` |

---

## gateway

The gateway keeps no sync state: it verifies a webhook and hands it to the orchestrator over
gRPC. One thing has to be shared between replicas — the record of deliveries already seen,
which refuses a replayed webhook. Point it at a Redis datasource of the bundle:

```cue
bundle: {
  datasources: [{redis: {tag: "broker", hosts: ["redis:6379"]}}]
  gateway_nonce_datasource: "redis-broker"
}
```

The datasource's `password` may be a string, a `{file: …}` or a `{ref: …}`; any character in
it is fine.

Replay protection never quietly gets weaker:

- **`APP_ENV=production` without `gateway_nonce_datasource`, or with one the gateway cannot
  reach or log in to, does not start.** Each replica would otherwise remember only the
  deliveries it saw itself, and a replay sent to another replica would not be caught.
- **If Redis fails later, a webhook that cannot be checked is refused** with `503`
  (`GW_REPLAY_PROTECTION_UNAVAILABLE`, `Retry-After: 5`) and is not recorded, so the platform's
  retry is the first time it is seen. Readiness reports `nonce_store unavailable` until Redis
  answers.
- **Outside production**, an operator who wants a development gateway with no Redis names the
  mode: `VARTRACK_ALLOW_DEGRADED=nonce_store`. The gateway then keeps deliveries in its own
  process, logs it at startup and lists it under `degraded` in `/health/readiness` for as long as
  it runs. Production refuses the mode whatever is named.

The rate limiter counts per replica, so the limit a client meets grows with the number of
replicas.

**Several orchestrator API replicas.** The gateway dials `dns:///<ORCHESTRATOR_ADDR>`, opens a connection to every address
the name resolves to, and sends each call to the next one (round robin). A call that did not reach a server
(`UNAVAILABLE`: a refused or lost connection) is made again, up to three times with 0.2 s to 1 s between, on another
replica; a call that ran out of time is not made again. When one replica dies, the calls in flight on it are made again
and the others take what follows; the circuit breaker counts a call after its retries, so it opens when every replica is
down, not when one is. The watcher's calls to the orchestrator are made the same way.

On Kubernetes, `ORCHESTRATOR_ADDR` must be a **headless** Service (`clusterIP: None`): its name resolves to every API pod. A
Service with a cluster IP is one address, and balances connections, not calls, so one gateway would send everything to one
pod. A gateway looks the name up again when a connection to one of the addresses is lost, so a pod that is added is
used from then on; until then (or until the gateway restarts) the pods it already had take the calls.

**A Git platform outage.** What the permission engine learned from a platform is kept 60 s (`AUTHZ_CACHE_TTL`). While the
platform cannot be reached (a refused or timed-out connection, or a 5xx), an answer that has expired is used for
`AUTHZ_STALE_IF_UNREACHABLE` more (5 minutes by default; `0` turns it off), so reads do not start to fail a minute into the
outage. A token the platform rejects is never answered from an old entry, and a platform that answers is always believed.
The first such answer for each platform in a minute is logged, and every one is counted (`gw_authz_stale_answers_total`).
A permission that was withdrawn can keep working for that long, only while the platform is down.

## orchestrator

The API receives webhooks and CLI requests over gRPC and queues a task; Celery workers run
the syncs. Scale the workers for throughput.

**One waiting sync per rule and branch.** A push to a branch queues a sync only when none of its rule and
branch waits: the API sets `vt:pending:<tenant>:<rule>:<repository>:<branch>` (the waiting task's id, 600 s) and leaves
the commit of every push that finds it set beside it. The task deletes the key when it starts, before it asks Git for
the newest commit, and applies the newest commit of the burst. A burst of sixty pushes in a second queues one or two
tasks, so the last commit does not wait behind fifty-nine syncs that have nothing left to do. A sync somebody asks for,
a dry run and a heal are never folded. Redis not answering queues the push as before.

**One sync per target at a time.** A sync takes a lock in Redis for every environment it
writes (`vt:sync-lock:<tenant>:<datasource>:<env>`), in a fixed order so two syncs never wait
on each other. A second sync of the same environment waits up to 300 s, then fails with
`another sync of <datasource>/<env> is still running`. The lock is a lease of 600 s — the
task time limit — so a worker that dies does not hold an environment for good.

**Share the caches.** Mount the same volume at `GIT_CACHE_DIR` and at `SCHEMA_CACHE_DIR` in
the API and in every worker on a host:

- `GIT_CACHE_DIR` holds one bare mirror per config repository. Clones and fetches of a
  repository are locked across the processes that share the directory (on Linux), and files
  are read by commit, so readers never see a half-updated mirror. At most
  `GIT_CACHE_MAX_ENTRIES` mirrors are kept; the least recently used go first, never one in use.
- `SCHEMA_CACHE_DIR` holds the tenants' schema repositories; a worker reads the clone the API
  made instead of cloning again.

Each host can have its own volume; a mirror is a cache and is cloned again where it is missing.

**What lives in Redis** (the one at `CELERY_BROKER_URL`). The Celery broker and results, the sync ledger (what each target
should hold, per file), the web UI's tasks and events, and the locks. Losing it loses that
history and the inventory prune works from: the next sync of a target prunes nothing, as on a
first sync. Run Redis with persistence (AOF) in production.

**Redis failing over.** Name Redis Sentinels instead of a Redis, and every client follows a failover with no restart:

```cue
bundle: {
  datasources: [{redis: {
    tag:             "broker"
    mode:            "SENTINEL"
    hosts:           ["sentinel-1:26379", "sentinel-2:26379", "sentinel-3:26379"]
    sentinel_master: "vartrack"
  }}]
  celery_broker_datasource:         "redis-broker"   // the broker, the ledger, the locks, the sessions
  gateway_nonce_datasource:         "redis-broker"   // the gateway's replay store
  watcher_leader_election_datasource: "redis-broker" // the watcher's leader lock
}
```

(or, in the environment, `CELERY_BROKER_URL=sentinel://s1:26379;sentinel://s2:26379;sentinel://s3:26379/0` with
`CELERY_SENTINEL_MASTER=vartrack`). The Redis sink takes the same block. Run three Sentinels, and AOF on the master and on
the replicas. A failover costs the calls in flight: a sync that cannot reach Redis while it lasts fails and is repeated by
the next push or the Git poll; a webhook that cannot be queued is answered `503` with `Retry-After`, and the platform
delivers it again. What the old master had not yet copied to the replica is lost with it, which is what AOF on the replicas
and a short replication lag are for. The e2e compose has a `sentinel` profile
that shuts a master down under the orchestrator's clients (`e2e/sentinel/failover.py`; its CI job is *sentinel failover*).

**When Redis does not answer.** The orchestrator's Redis clients wait 0.5 s to connect and 1 s for an answer, and after three
failures in a row stop asking for 5 s, so a call fails at once and a page does not wait a timeout for each of the
eight calls it makes. A process that already holds the ledger (the web UI's reads, below) keeps answering from it, and the
answer carries `stale`, the time since the process stopped checking: the web UI shows a bar. A process that holds nothing
answers with an error, as the ledger's own read would. Syncs need Redis (the locks, the broker): they wait and are
repeated.

**What the web UI's reads cost.** The API keeps what it read of the ledger (the environments, the newest tasks and events)
and reads it again only when something was written: each write raises a count in Redis, and a request that finds the
count it already holds answers from memory. A rule's page is built once for as long as nothing it shows changed, for at
most five seconds. The permission engine's answers are kept for each signed-in session for `UI_PERMISSION_CACHE_SECONDS`
(15), so a permission that was withdrawn works for at most that long on top of the engine's own 60 seconds; sign-out drops
them, and a page asks for all of a rule's environments in one call. While Redis does not answer, a process that already
holds the ledger keeps answering from it.

**Sessions while Redis is down.** A signed-in session lives in Redis. A process keeps the sessions it read for
`UI_SESSION_STALE_SECONDS` (300) and uses them only while Redis does not answer, so the web UI's reads go on being answered
(with `stale`) instead of asking everyone to sign in again. A sign-out or an expiry that happens during the outage takes
effect when Redis is back; a session this process never read is refused.

**Several API processes.** One API process answers on one core, about 13 ms of it for a page of the web UI. Set
`api.processes` ([`api`](../configuration/bundle.md#api), or `VARTRACK_API_PROCESSES`) and start the API with
`python -m app.api` to serve HTTP from more. The first process runs the gRPC server on `GRPC_PORT`, the admin port
(`/health` and `/metrics`) and the schema refresh; the others serve HTTP only, keep their own clones of the schemas under
`SCHEMA_CACHE_DIR`, and are not scraped (the API's metrics are the first process's). When the first stops, the next
process that starts takes its place. Each process refuses a request past `api.max_in_flight` (64) at once with `503` and
`Retry-After: 1` (`vartrack_api_refused_total`), and the web UI asks a refused read once more.

## scheduler

One per deployment: it queues the [Git poll](../services/orchestrator.md#the-scheduler-and-the-git-poll), and a worker
runs it. It holds no state worth keeping. While it is down no lost webhook is found, pushes keep syncing, and the next
pass after it returns catches up. A second one does no harm, because only one pass runs an interval, and both log a
warning that names the other.

## watcher

Every replica asks the orchestrator for the rules to watch, but only the leader polls and
heals; the others stay idle until it stops. Leader election needs a lock in Redis or
ZooKeeper:

```cue
bundle: {
  watcher_leader_election_datasource: "redis"   // or "zookeeper", or a tagged one
}
```

If the leader stops, another replica takes over within one lock period (15 s with Redis).
The watcher keeps no state of its own, so a new leader starts where the last one stopped.

---

## Workers: how many syncs at once

The syncs that can run at once are **the containers times the processes in each**:

- **Processes in a container:** `workers.concurrency` in `config.cue` (default 4, 1 to 64). A machine that needs another number sets `VARTRACK_WORKER_CONCURRENCY` in its environment, which is over `config.cue`. The worker logs where its number came from when it starts. See [`workers`](../configuration/bundle.md#workers).
- **Containers:** this is not set in `config.cue`, because varTrack does not start its own containers. With Docker Compose:

  ```bash
  docker compose up -d --scale orchestrator-worker=3    # three containers, 12 syncs at once with the default 4
  ```

  On Kubernetes it is the worker Deployment's `replicas`, which you write: varTrack ships no chart.

**A limit per store.** `workers.concurrency` and the number of containers say how many syncs run at once in all; [`sync_limits`](../configuration/bundle.md#sync_limits) say how many of them may write to one store (or one server behind several datasources) at once, however many workers there are. The two apply together: a sync that finds its store's slots taken waits a few seconds and then goes back on the queue, so it does not hold a worker process while it waits.

Replicas share Redis, so a task goes to whichever worker is free. Each pool process keeps its own clone of the tenants' schemas and loads them when it starts, so a worker is ready for its first sync as soon as its processes are up.

**What one machine did.** Measured on the e2e stack in Docker Desktop (4 CPUs, 5.8 GiB), with 400 push webhooks sent at once to a Mongo, a Redis and an S3 rule. The median of 3 runs:

| Pool processes | Syncs per second | One sync, in the worker | Waiting in the queue | Worker memory |
|---|---|---|---|---|
| 1 | 11.7 | 59 ms | 1.7 s | 172 MiB |
| 2 | 22.1 | 67 ms | 0.76 s | 268 MiB |
| 4 (the default) | 24.6 | 94 ms | 0.54 s | 466 MiB |
| 8 | 31.1 | 147 ms | 0.36 s | 819 MiB |
| 16 | 32.5 | 294 ms | 0.17 s | 1526 MiB |

- A second process doubled the throughput. After that the gains were small and uneven (4 and 8 processes added 11% and 40% over 2), because the processes share the CPUs and each sync gets slower. 16 processes did no more than 8, with twice the memory.
- A pool process that took 1000 syncs without being replaced stayed at 134 MiB, so `workers.max_tasks_per_child` is a safeguard for stores whose client libraries leak, not something this workload needs.
- Every sync finished in every run.

These are one laptop's numbers and say how the settings compare, not what your hosts will do. To find yours: start at the default, raise `workers.concurrency` while syncs wait in the queue and the machine has CPU and memory to spare, and stop when a single sync's own time starts to rise. `e2e/load/sweep.py` repeats this measurement on the e2e stack.

**What reads, webhooks and outages cost.** The same load campaign was run before and after the work on reads, webhook
intake, commit to live and outages. varTrack ran from source on one Windows laptop, each process pinned to the same 4
physical cores, the load from k6 in Docker with a fixed arrival rate and a 10 s timeout. One API, one gateway, one worker
of 4 threads unless it says otherwise:

| | Before | After |
|---|---|---|
| Reads at 30 a second with 2 webhooks a second, p95 | 27.6 ms | 9.2 ms |
| The same for 15 minutes, p95 / p99.9 | 92 / 981 ms | 16.5 / 1059 ms, no read failed |
| Highest rate with p95 up to 200 ms, rules list / one rule | 50 / 100 a second | 100 / 100 a second |
| Reads at 4 times the load (stress), p95 of the answers | 33.5 s | 0.41 s |
| Share of requests that failed in the stress and the spike | 9% and 78% | 37% and 41% (connections that timed out, and refused webhooks) |
| Unsigned webhooks refused at 20 / 40 / 80 / 160 a second | 41 / 87 / 97 / 99% | 0 / 65 / 94 / 92% |
| A commit to every rule live, 1 a second, p50 / p95 | 5.6 / 48 s | 2.2 / 4.9 s |
| The same with 4 workers | 8.9 / 20 s | 4.1 / 7.0 s |
| Redis down 60 s: reads failed | 36% | 0% (the reads said `stale`; the webhooks were answered 503) |
| The Git platform down 60 s: reads failed | 10.1% | 0% |
| The API down 60 s: requests failed | 42% | 42% |
| The API crashing and starting again: requests failed | not measured | 3.4% |
| A worker, the watcher or the scheduler crashing: requests failed | 0% | 0% |

What the table does not show. One API process still answers on one core: it keeps p95 under 200 ms to 100 requests a
second, and above that requests wait for the core, or are refused. Webhooks that carry no signature all count against
their sender in the rate limiter, which is the reason for the refusals above; a signed delivery does not, but this run did
not measure signed deliveries. With two API processes behind a client that spreads the calls, a crash of the one the
gateway dials is not hidden: the gateway needs a name that resolves to every API (the headless Service above) to spread
its calls, which one laptop with one address could not show. These are one laptop's numbers: they say how the settings
compare, not what your hosts will do.

## Sizing notes

| Knob | Effect |
|---|---|
| `workers.concurrency` (config.cue; `VARTRACK_WORKER_CONCURRENCY`; default 4) | Syncs one worker container runs at once |
| `workers.max_tasks_per_child` (config.cue; `VARTRACK_WORKER_MAX_TASKS_PER_CHILD`; default 200) | Syncs a pool process does before it is replaced; `0` never replaces one |
| `SCHEMA_WARM_TIMEOUT` (10) | Seconds a new pool process waits for the tenants' schemas before it takes work; `0` turns the warm start off |
| `POLL_INTERVAL` (watcher, 60 s) | How often drift is checked; each poll makes the orchestrator read every `self_heal` datasource |
| `sync_mode` | `GIT_SMART_REPAIR` reads the sink before writing and writes only what differs (nothing, when the sink already holds the file); `AUTO` uses it above 500 keys |
| `GIT_CACHE_MAX_ENTRIES` (20) | Mirrors kept on disk per cache directory |
| `SCHEMA_TTL_SECONDS` (300) | How often a tenant's schema repository is refreshed |
