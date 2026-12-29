# Monitoring

Each service has an admin port, separate from the traffic it serves, with its health checks
and Prometheus metrics. Traces go to OpenTelemetry, and logs are JSON lines that can also be
shipped to Elasticsearch.

---

## Health checks

| Service | Port (default) | Liveness | Readiness | Metrics |
|---|---|---|---|---|
| gateway | `ADMIN_ADDR` (`:9090`) | `GET /health/liveness` | `GET /health/readiness` — the orchestrator connection is ready | `GET /metrics` |
| orchestrator | `ADMIN_PORT` (`9090`) | `GET /health/liveness` | `GET /health/readiness` | `GET /metrics` |
| watcher | `ADMIN_ADDR` (`:9091`) | `GET /health/liveness` | `GET /health/readiness` | `GET /metrics` |

Readiness answers with more than a status. The orchestrator lists every dependency it has
checked (`config.cue`, `git`, `secrets`, `redis`, `schemas:<tenant>`) as `ok`, `stale` (the last
good value is in use, with why and since when) or `unavailable`, and every weaker mode that is on
under `degraded`. It is **not ready while `config.cue` cannot be read**; a tenant whose schema
repository is down is listed but does not take the service out of rotation. The gateway is not
ready while the Redis that remembers webhook deliveries does not answer, and lists `degraded` too.

`/healthz` is an alias of readiness on the gateway and of liveness on the orchestrator and
the watcher. The gateway's admin port also serves `/debug/pprof/` and, with `auth.opa`,
`POST /admin/opa/reload`; keep it off the public network.

The orchestrator's admin port binds to loopback unless `ADMIN_HOST` says otherwise, and once
`INTERNAL_AUTH_SECRET` is set everything on it except the health probes needs an admin grant
([Internal authentication](internal-auth.md#scraping-the-admin-port)). For Kubernetes probes,
use the API port's `/v1/health/liveness` and `/v1/health/readiness`, which stay open.

The orchestrator also starts a Prometheus scrape server of its own when `PROM_ENABLED=true`,
on `PROM_PORT` (`9090`) at `PROM_METRICS_PATH` (`/metrics`). When both are on one host, give
them different ports — the e2e stack uses `ADMIN_PORT=9093` and `PROM_PORT=9090`.

---

## Metrics

### gateway (`gw_`)

| Metric | Type | Labels | What |
|---|---|---|---|
| `gw_webhooks_total` | counter | `datasource`, `platform`, `event_type`, `outcome` | Webhooks received, by result |
| `gw_webhook_processing_seconds` | histogram | `datasource`, `platform`, `event_type` | Receipt to the orchestrator's acknowledgement |
| `gw_webhook_payload_bytes` | histogram | `platform` | Webhook body size |
| `gw_orchestrator_requests_total` | counter | `rpc_method`, `status` | gRPC calls to the orchestrator |
| `gw_orchestrator_request_duration_seconds` | histogram | `rpc_method` | Their latency |
| `gw_orchestrator_connection_state` | gauge | `state` | 1 for the gRPC connection's current state |
| `gw_circuit_breaker_state` | gauge | — | 0 closed, 1 open, 2 half-open |
| `gw_circuit_breaker_state_changes_total` | counter | `from_state`, `to_state` | Breaker transitions |
| `gw_circuit_breaker_open_rejections_total` | counter | — | Requests refused while open |
| `gw_authz_stale_answers_total` | counter | `platform` | Permission answers given from an expired entry because the Git platform could not be reached |
| `gw_rate_limit_hits_total` | counter | `limiter_type`, `scope` | Requests refused by the rate limiter |
| `gw_secret_resolutions_total` | counter | `manager`, `outcome` | Secret lookups (`hit`, `miss`, `error`) |
| `gw_secret_cache_size` | gauge | — | Secrets held in the cache |
| `gw_http_requests_total`, `gw_http_request_duration_seconds`, `gw_http_request_body_bytes`, `gw_http_active_requests` | | `method`, `path`, … | Every HTTP request |
| `gw_build_info` | gauge | `version`, `commit`, `go_version` | Always 1 |

### orchestrator (`orch_`)

| Metric | Type | Labels | What |
|---|---|---|---|
| `vartrack_dependency_up` | gauge | `dependency` | `1` while `config.cue`, `git`, `secrets`, `redis` or `schemas:<tenant>` is usable (a stale last-good value counts), `0` when it is not |
| `orch_webhooks_total` | counter | `datasource`, `platform`, `outcome` | Webhooks queued for a worker |
| `orch_webhook_dispatch_duration_seconds` | histogram | `datasource`, `platform` | gRPC receipt to the task being queued |
| `orch_tasks_total` | counter | `task_name`, `queue`, `status` | Task runs |
| `orch_task_duration_seconds` | histogram | `task_name`, `queue` | Task run time |
| `orch_task_retries_total` | counter | `task_name` | Task retries |
| `orch_task_queue_depth` | gauge | `queue` | Messages waiting per queue |
| `vartrack_task_queue_wait_seconds` | histogram | — | How long a sync task sat on the queue: from being queued to a worker starting it (counted once, at its first start) |
| `vartrack_task_lock_wait_seconds` | histogram | — | How long a sync task waited for the [sync locks](high-availability.md#orchestrator) of the places it writes |
| `orch_etl_stage_duration_seconds` | histogram | `stage` | Each pipeline stage |
| `orch_etl_files_total` | counter | `outcome` | Files processed |
| `orch_etl_keys_total` | counter | — | Flat keys read |
| `orch_sink_write_duration_seconds` | histogram | `sink`, `sync_mode` | Write time per file |
| `orch_sink_keys_written_total` | counter | `sink`, `datasource` | Keys written |
| `orch_sink_keys_unchanged_total` | counter | `sink`, `datasource` | Keys a smart repair found already as Git has them and did not write |
| `orch_sink_keys_pruned_total` | counter | `sink`, `datasource` | Keys pruned |
| `orch_newer_commit_applied_total` | counter | `datasource` | Pushes that applied a newer commit of their branch than the one they named |
| `orch_push_folded_total` | counter | `datasource` | Pushes that queued no sync because one of their rule and branch was waiting already |
| `orch_same_commit_skipped_total` | counter | `datasource` | Files a push did not write because an earlier sync had already applied its commit |
| `orch_git_poll_runs_total` | counter | `outcome` | Passes of the [Git poll](../services/orchestrator.md#the-scheduler-and-the-git-poll): `ok`, `errors` (a repository or a branch could not be checked) or `failed` |
| `orch_git_poll_behind_total` | counter | `datasource` | Branches the Git poll found ahead of the sink and synced: pushes whose webhook never arrived |
| `orch_git_poll_duration_seconds` | histogram | — | One pass of the Git poll |
| `orch_ledger_files_let_go_total` | counter | `datasource` | Files a rule stopped reading that a complete sync let go of an environment's desired state |
| `orch_sink_keys_left_total` | counter | `datasource` | Keys a let-go file wrote that stay in the sink (prune is off, or held them back) |
| `orch_sink_errors_total` | counter | `sink`, `operation` | Write, prune and rollback errors (`operation`: `write`, `prune`, `rollback`) |
| `orch_sink_not_rolled_back_total` | counter | `sink` | Files a failed sync left written: the sink cannot take a write back (every sink but MongoDB), or tried to and could not |
| `orch_mongo_write_duration_seconds`, `orch_mongo_documents_written_total`, `orch_mongo_documents_pruned_total`, `orch_mongo_errors_total` | | as above for the MongoDB sink | Deprecated: the former names of the `orch_sink_*` series, which they counted for **every** sink. They are now fed by the MongoDB sink only, and go in the next release |
| `orch_git_fetch_duration_seconds` | histogram | `outcome` | Reading a file from Git |
| `orch_schema_operations_total` | counter | `operation`, `outcome` | Schema repository operations |
| `orch_schema_clone_duration_seconds` | histogram | `tenant_id` | Schema repository clones and refreshes |
| `orch_grpc_requests_total`, `orch_grpc_request_duration_seconds` | | `rpc_method`, … | Inbound gRPC |
| `orch_http_requests_total`, `orch_http_request_duration_seconds`, `orch_http_request_body_bytes`, `orch_http_active_requests` | | `method`, `path`, … | Inbound HTTP |
| `orch_build_info` | gauge | `version`, `commit`, `python_version` | Always 1 |

### watcher (`vartrack_watcher_`)

| Metric | Type | Labels | What |
|---|---|---|---|
| `vartrack_watcher_up` | gauge | `datasource` | 1 while a rule's poll loop runs |
| `vartrack_watcher_build_info` | gauge | `version`, `commit`, `go_version` | Always 1 |

`vartrack_watcher_drift_detected_total`, `vartrack_watcher_heal_triggered_total`,
`vartrack_watcher_heal_failed_total` and `vartrack_watcher_poll_duration_seconds` are
registered but not recorded by the current watcher: they stay at zero. Until they are, follow
drift with the web UI's **Environments** page and the `DriftDetected`, `HealSucceeded` and
`HealFailed` events.

---

## Alerts worth having

| Alert | Expression (sketch) |
|---|---|
| Webhooks refused | `sum(rate(gw_webhooks_total{outcome!="success"}[15m])) > 0` — check the `outcome` values your gateway reports |
| Orchestrator unreachable from the gateway | `gw_circuit_breaker_state == 1` |
| Tasks failing | `sum(rate(orch_tasks_total{status="failure"}[15m])) > 0` |
| Queue backing up | `orch_task_queue_depth > 100` for 10 minutes |
| A rule's watcher stopped | `vartrack_watcher_up == 0` |
| Webhooks are being lost | `increase(orch_git_poll_behind_total[1h]) > 0`: the pushes still reach the sink, late; look at the webhook's deliveries on the Git server |
| Service down | the readiness check failing |
| A dependency is down | `vartrack_dependency_up == 0` — the label says which |
| A weaker mode is on | `/health/readiness` shows a non-empty `degraded` |

The label values (`outcome`, `status`) are the ones the services emit; look at a scrape
(`curl :9090/metrics`) before writing an alert on them.

---

## Traces and logs

| | gateway | orchestrator | watcher |
|---|---|---|---|
| OpenTelemetry | `OTEL_ENABLED`, `OTEL_ENDPOINT` (`otel-collector:4317`), `OTEL_SERVICE_NAME` | `OTEL_ENABLED`, `JAEGER_ENABLED`, `JAEGER_ENDPOINT` | `OTEL_ENABLED` |
| Elasticsearch | `ELK_ENABLED`, `ES_ENDPOINTS`, `ES_INDEX` | `ELK_ENABLED` | `ELK_ENABLED` |
| Log level | `LOG_LEVEL` | `LOG_LEVEL` | `LOG_LEVEL` |

All variables are in [Environment variables](../reference/environment-variables.md).

**Fields in a log line.** Every orchestrator line written while a request runs carries its
`request_id` and `correlation_id` (the `X-Request-ID` and `X-Correlation-ID` the response
echoes). Every line a task writes carries its `task_id`, the id `vt task list` shows. When a
failure is shown to a person, the line that holds the whole error carries `error_id`,
`error_kind` and, when a store failed, `store`. With `OTEL_ENABLED` the same failure is also
recorded as an exception event on the current span, and `error_id` is that span's trace id,
so a trace leads to the log line and the log line to the trace. See
[What an error says](troubleshooting.md#what-an-error-says).
