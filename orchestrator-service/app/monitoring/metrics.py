"""
app/monitoring/metrics.py
──────────────────────────
OrchestratorMetrics — central Prometheus registry for the orchestrator service.

Design: typed Inc/Observe/Set methods so call-sites never touch prometheus
internals directly.

Non-global registry:
    CollectorRegistry() instead of the default global REGISTRY — avoids
    test-time conflicts and makes the registry injectable.

All metrics share the "orch_" namespace following Prometheus naming conventions.
"""
from __future__ import annotations

import threading


class OrchestratorMetrics:
    """Central metrics registry for the orchestrator service."""

    # Singleton — created once by init(), shared everywhere.
    _instance: OrchestratorMetrics | None = None
    _lock: threading.Lock = threading.Lock()

    def __init__(self) -> None:
        try:
            from prometheus_client import (
                CollectorRegistry,
                Counter,
                Gauge,
                Histogram,
            )
        except ImportError as exc:
            raise RuntimeError(
                "prometheus_client is required: pip install prometheus-client"
            ) from exc

        # Non-global registry — avoids test-time conflicts with the default global REGISTRY.
        self._registry = CollectorRegistry(auto_describe=True)

        # ── HTTP layer ─────────────────────────────────────────────────────────

        self._http_requests_total = Counter(
            "orch_http_requests_total",
            "Total HTTP requests received, by method, path, and status code.",
            ["method", "path", "status_code"],
            registry=self._registry,
        )
        self._http_request_duration_seconds = Histogram(
            "orch_http_request_duration_seconds",
            "End-to-end HTTP request latency.",
            ["method", "path"],
            buckets=[.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10],
            registry=self._registry,
        )
        self._http_request_body_bytes = Histogram(
            "orch_http_request_body_bytes",
            "Inbound HTTP request body size in bytes.",
            ["path"],
            buckets=[256, 1024, 4096, 16_384, 65_536, 262_144, 1_048_576, 4_194_304],
            registry=self._registry,
        )
        self._http_active_requests = Gauge(
            "orch_http_active_requests",
            "Number of currently in-flight HTTP requests.",
            ["method", "path"],
            registry=self._registry,
        )

        # ── Webhook processing (inbound from gateway gRPC) ─────────────────────

        self._webhooks_total = Counter(
            "orch_webhooks_total",
            "Total webhooks dispatched to Celery, by datasource, platform, and outcome.",
            ["datasource", "platform", "outcome"],
            registry=self._registry,
        )
        self._webhook_dispatch_duration_seconds = Histogram(
            "orch_webhook_dispatch_duration_seconds",
            "Time from gRPC receipt to Celery task enqueue.",
            ["datasource", "platform"],
            buckets=[.001, .005, .01, .025, .05, .1, .25, .5, 1],
            registry=self._registry,
        )

        # ── Celery task metrics ────────────────────────────────────────────────

        self._task_duration_seconds = Histogram(
            "orch_task_duration_seconds",
            "Celery task end-to-end execution time in seconds.",
            ["task_name", "queue"],
            buckets=[.1, .5, 1, 2.5, 5, 10, 30, 60, 120, 300],
            registry=self._registry,
        )
        self._task_total = Counter(
            "orch_tasks_total",
            "Total Celery task executions, by task name, queue, and status.",
            ["task_name", "queue", "status"],   # status: success|failure|retry|dlq
            registry=self._registry,
        )
        self._task_retries_total = Counter(
            "orch_task_retries_total",
            "Total Celery task retries, by task name.",
            ["task_name"],
            registry=self._registry,
        )
        self._task_queue_depth = Gauge(
            "orch_task_queue_depth",
            "Approximate number of messages in each Celery queue.",
            ["queue"],
            registry=self._registry,
        )

        # ── Sync limits (config.cue's sync_limits) ─────────────────────────────
        self._sync_slots_in_use = Gauge(
            "vartrack_sync_slots_in_use",
            "Slots of a sync limit held by a sync now.",
            ["limit"],
            registry=self._registry,
        )
        self._sync_slots_max = Gauge(
            "vartrack_sync_slots_max",
            "Slots a sync limit gives: its max_at_once.",
            ["limit"],
            registry=self._registry,
        )
        self._api_refused_total = Counter(
            "vartrack_api_refused_total",
            "Requests the API refused with 503 at once because api.max_in_flight were already being answered.",
            registry=self._registry,
        )
        self._sync_slot_waits_total = Counter(
            "vartrack_sync_slot_waits_total",
            "Syncs that asked for a slot of a limit and found none free, by how it ended: "
            "got (a slot came free in time), requeued (back on the queue), gave_up (waited as long as allowed).",
            ["limit", "outcome"],
            registry=self._registry,
        )
        self._sync_slot_wait_seconds = Histogram(
            "vartrack_sync_slot_wait_seconds",
            "How long a sync waited for a slot of a limit, from its first ask to the slot being granted.",
            ["limit"],
            buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
            registry=self._registry,
        )
        self._task_queue_wait_seconds = Histogram(
            "vartrack_task_queue_wait_seconds",
            "How long a sync task sat on the queue: from when it was queued to when a worker started it (a task that "
            "came back from the queue for a slot is counted once, at its first start).",
            buckets=(0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 60, 300),
            registry=self._registry,
        )
        self._task_lock_wait_seconds = Histogram(
            "vartrack_task_lock_wait_seconds",
            "How long a sync task waited for the sync locks of the places it writes (a second sync of the same place "
            "holds them), added up over its locks.",
            buckets=(0.001, 0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 120, 300),
            registry=self._registry,
        )
        self._older_commit_skipped_total = Counter(
            "vartrack_older_commit_skipped_total",
            "Files a sync did not write because a newer commit of them was already written.",
            ["datasource"],
            registry=self._registry,
        )

        self._same_commit_skipped_total = Counter(
            "orch_same_commit_skipped_total",
            "Files a push did not write because an earlier sync had already applied its commit.",
            ["datasource"],
            registry=self._registry,
        )
        self._newer_commit_applied_total = Counter(
            "orch_newer_commit_applied_total",
            "Pushes that applied a newer commit of their branch than the one they named.",
            ["datasource"],
            registry=self._registry,
        )
        self._push_folded_total = Counter(
            "orch_push_folded_total",
            "Pushes that queued no sync of their own because one of their rule and branch was waiting already.",
            ["datasource"],
            registry=self._registry,
        )

        self._git_poll_runs_total = Counter(
            "orch_git_poll_runs_total",
            "Passes of the Git poll, by how they ended: ok, errors (a repository or branch failed), failed.",
            ["outcome"],
            registry=self._registry,
        )
        self._git_poll_behind_total = Counter(
            "orch_git_poll_behind_total",
            "Syncs the Git poll queued: branches that had moved and that no webhook had synced.",
            ["datasource"],
            registry=self._registry,
        )
        self._git_poll_duration_seconds = Histogram(
            "orch_git_poll_duration_seconds",
            "Duration of one pass of the Git poll in seconds.",
            buckets=[.05, .1, .5, 1, 5, 10, 30, 60, 300],
            registry=self._registry,
        )

        self._dependency_up = Gauge(
            "vartrack_dependency_up",
            "1 when the dependency (config.cue, git, secrets, schemas:<tenant>, redis) is usable, "
            "0 when it is not; a stale last-good value counts as 1 and shows in readiness.",
            ["dependency"],
            registry=self._registry,
        )

        # ── ETL pipeline stage metrics ─────────────────────────────────────────

        self._etl_stage_duration_seconds = Histogram(
            "orch_etl_stage_duration_seconds",
            "Duration of each ETL pipeline stage in seconds.",
            ["stage"],   # payload | etl | sync
            buckets=[.01, .05, .1, .5, 1, 5, 10, 30, 60],
            registry=self._registry,
        )
        self._etl_files_total = Counter(
            "orch_etl_files_total",
            "Total files processed by ETL, by stage outcome.",
            ["outcome"],   # ok | empty | skipped | error | validation_failed | aborted
            registry=self._registry,
        )
        self._etl_keys_total = Counter(
            "orch_etl_keys_total",
            "Total flat keys extracted across all ETL runs.",
            registry=self._registry,
        )

        # ── Sink metrics: every datasource's writes, named by the sink that made them ──

        self._sink_write_duration_seconds = Histogram(
            "orch_sink_write_duration_seconds",
            "Write duration of one file, by sink, in seconds.",
            ["sink", "sync_mode"],   # sink: mongo | redis | zookeeper | s3 | linux_server | configmap | helm | sql
            buckets=[.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5],
            registry=self._registry,
        )
        self._sink_keys_written_total = Counter(
            "orch_sink_keys_written_total",
            "Total keys written, by sink and datasource.",
            ["sink", "datasource"],
            registry=self._registry,
        )
        self._sink_keys_unchanged_total = Counter(
            "orch_sink_keys_unchanged_total",
            "Total keys a smart repair found already as Git has them and did not write, by sink and datasource.",
            ["sink", "datasource"],
            registry=self._registry,
        )
        self._sink_keys_pruned_total = Counter(
            "orch_sink_keys_pruned_total",
            "Total keys pruned (stale keys removed), by sink and datasource.",
            ["sink", "datasource"],
            registry=self._registry,
        )
        self._ledger_files_let_go_total = Counter(
            "orch_ledger_files_let_go_total",
            "Files a rule stopped reading that a complete sync let go of an environment's desired state, by datasource.",
            ["datasource"],
            registry=self._registry,
        )
        self._sink_keys_left_total = Counter(
            "orch_sink_keys_left_total",
            "Keys written by a file the rule no longer reads that stay in the sink (prune is off, or held them back), "
            "by datasource.",
            ["datasource"],
            registry=self._registry,
        )
        self._sink_errors_total = Counter(
            "orch_sink_errors_total",
            "Total sink write/prune/rollback errors, by sink.",
            ["sink", "operation"],   # write | prune | rollback
            registry=self._registry,
        )
        self._sink_not_rolled_back_total = Counter(
            "orch_sink_not_rolled_back_total",
            "Files a failed sync left written because the sink cannot take a write back (or tried and failed).",
            ["sink"],
            registry=self._registry,
        )

        # ── MongoDB sink metrics (the former names, fed by the Mongo sink only; to be removed) ──

        self._mongo_write_duration_seconds = Histogram(
            "orch_mongo_write_duration_seconds",
            "MongoDB write operation duration in seconds. Deprecated: orch_sink_write_duration_seconds{sink=\"mongo\"}.",
            ["sync_mode"],   # GIT_UPSERT_ALL | GIT_SMART_REPAIR
            buckets=[.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5],
            registry=self._registry,
        )
        self._mongo_documents_written_total = Counter(
            "orch_mongo_documents_written_total",
            "Total key-value documents written to MongoDB.",
            ["datasource", "sync_mode"],
            registry=self._registry,
        )
        self._mongo_documents_pruned_total = Counter(
            "orch_mongo_documents_pruned_total",
            "Total documents pruned from MongoDB (stale keys removed).",
            ["datasource"],
            registry=self._registry,
        )
        self._mongo_errors_total = Counter(
            "orch_mongo_errors_total",
            "Total MongoDB write/prune errors.",
            ["operation"],   # write | prune | rollback
            registry=self._registry,
        )

        # ── gRPC server metrics (inbound from gateway) ─────────────────────────

        self._grpc_requests_total = Counter(
            "orch_grpc_requests_total",
            "Total inbound gRPC requests, by method and status.",
            ["rpc_method", "status"],
            registry=self._registry,
        )
        self._grpc_request_duration_seconds = Histogram(
            "orch_grpc_request_duration_seconds",
            "Inbound gRPC request handling duration in seconds.",
            ["rpc_method"],
            buckets=[.001, .005, .01, .025, .05, .1, .25, .5, 1, 2.5],
            registry=self._registry,
        )

        # ── Schema registry metrics ────────────────────────────────────────────

        self._schema_operations_total = Counter(
            "orch_schema_operations_total",
            "Total schema registry operations, by operation and outcome.",
            ["operation", "outcome"],   # operation: get|clone|invalidate; outcome: hit|miss|error
            registry=self._registry,
        )
        self._schema_clone_duration_seconds = Histogram(
            "orch_schema_clone_duration_seconds",
            "Duration of schema repo clone/pull operations in seconds.",
            ["tenant_id"],
            buckets=[.5, 1, 2.5, 5, 10, 30, 60],
            registry=self._registry,
        )

        # ── Git extractor metrics ──────────────────────────────────────────────

        self._git_fetch_duration_seconds = Histogram(
            "orch_git_fetch_duration_seconds",
            "Duration of git file fetch operations in seconds.",
            ["outcome"],   # ok | error | cache_hit
            buckets=[.05, .1, .25, .5, 1, 2.5, 5, 10, 30],
            registry=self._registry,
        )

        # ── Build / process info ───────────────────────────────────────────────

        self._build_info = Gauge(
            "orch_build_info",
            "Orchestrator service build information. Always 1.",
            ["version", "commit", "python_version"],
            registry=self._registry,
        )

    # ── HTTP methods ──────────────────────────────────────────────────────────

    def inc_http_request(self, method: str, path: str, status_code: str) -> None:
        self._http_requests_total.labels(method, path, status_code).inc()

    def observe_http_duration(self, method: str, path: str, seconds: float) -> None:
        self._http_request_duration_seconds.labels(method, path).observe(seconds)

    def observe_http_body_bytes(self, path: str, nbytes: float) -> None:
        self._http_request_body_bytes.labels(path).observe(nbytes)

    def inc_active_requests(self, method: str, path: str) -> None:
        self._http_active_requests.labels(method, path).inc()

    def dec_active_requests(self, method: str, path: str) -> None:
        self._http_active_requests.labels(method, path).dec()

    # ── Webhook methods ───────────────────────────────────────────────────────

    def inc_webhook(self, datasource: str, platform: str, outcome: str) -> None:
        self._webhooks_total.labels(datasource, platform, outcome).inc()

    def observe_webhook_dispatch(self, datasource: str, platform: str, seconds: float) -> None:
        self._webhook_dispatch_duration_seconds.labels(datasource, platform).observe(seconds)

    # ── Celery task methods ───────────────────────────────────────────────────

    def observe_task_duration(self, task_name: str, queue: str, seconds: float) -> None:
        self._task_duration_seconds.labels(task_name, queue).observe(seconds)

    def inc_task(self, task_name: str, queue: str, status: str) -> None:
        self._task_total.labels(task_name, queue, status).inc()

    def inc_task_retry(self, task_name: str) -> None:
        self._task_retries_total.labels(task_name).inc()

    def set_queue_depth(self, queue: str, depth: float) -> None:
        self._task_queue_depth.labels(queue).set(depth)

    def set_dependency_up(self, dependency: str, up: bool) -> None:
        self._dependency_up.labels(dependency).set(1 if up else 0)

    # ── Sync limit methods ────────────────────────────────────────────────────

    def set_sync_slots(self, limit: str, in_use: int, maximum: int) -> None:
        self._sync_slots_in_use.labels(limit).set(in_use)
        self._sync_slots_max.labels(limit).set(maximum)

    def inc_api_refused(self) -> None:
        self._api_refused_total.inc()

    def inc_sync_slot_wait(self, limit: str, outcome: str) -> None:
        self._sync_slot_waits_total.labels(limit, outcome).inc()

    def observe_sync_slot_wait(self, limit: str, seconds: float) -> None:
        self._sync_slot_wait_seconds.labels(limit).observe(seconds)

    def observe_task_queue_wait(self, seconds: float) -> None:
        self._task_queue_wait_seconds.observe(seconds)

    def observe_task_lock_wait(self, seconds: float) -> None:
        self._task_lock_wait_seconds.observe(seconds)

    def inc_older_commit_skipped(self, datasource: str) -> None:
        self._older_commit_skipped_total.labels(datasource).inc()

    def inc_same_commit_skipped(self, datasource: str) -> None:
        self._same_commit_skipped_total.labels(datasource).inc()

    def inc_git_poll_behind(self, datasource: str) -> None:
        self._git_poll_behind_total.labels(datasource).inc()

    def observe_git_poll(self, outcome: str, seconds: float) -> None:
        self._git_poll_runs_total.labels(outcome).inc()
        self._git_poll_duration_seconds.observe(seconds)

    def inc_newer_commit_applied(self, datasource: str) -> None:
        self._newer_commit_applied_total.labels(datasource).inc()

    def inc_push_folded(self, datasource: str) -> None:
        self._push_folded_total.labels(datasource).inc()

    # ── ETL pipeline methods ──────────────────────────────────────────────────

    def observe_etl_stage(self, stage: str, seconds: float) -> None:
        self._etl_stage_duration_seconds.labels(stage).observe(seconds)

    def inc_etl_file(self, outcome: str) -> None:
        self._etl_files_total.labels(outcome).inc()

    def inc_etl_keys(self, count: int) -> None:
        self._etl_keys_total.inc(count)

    # ── Sink methods ──────────────────────────────────────────────────────────
    # The orch_mongo_* series are the former names of these, kept for one release and fed by the Mongo sink only.

    def observe_sink_write(self, sink: str, sync_mode: str, seconds: float) -> None:
        self._sink_write_duration_seconds.labels(sink, sync_mode).observe(seconds)
        if sink == "mongo":
            self.observe_mongo_write(sync_mode, seconds)

    def inc_sink_written(self, sink: str, datasource: str, sync_mode: str, count: int) -> None:
        if count > 0:
            self._sink_keys_written_total.labels(sink, datasource).inc(count)
            if sink == "mongo":
                self.inc_mongo_written(datasource, sync_mode, count)

    def inc_sink_unchanged(self, sink: str, datasource: str, count: int) -> None:
        if count > 0:
            self._sink_keys_unchanged_total.labels(sink, datasource).inc(count)

    def inc_sink_pruned(self, sink: str, datasource: str, count: int) -> None:
        if count > 0:
            self._sink_keys_pruned_total.labels(sink, datasource).inc(count)
            if sink == "mongo":
                self.inc_mongo_pruned(datasource, count)

    def inc_files_let_go(self, datasource: str, count: int) -> None:
        if count > 0:
            self._ledger_files_let_go_total.labels(datasource).inc(count)

    def inc_keys_left(self, datasource: str, count: int) -> None:
        if count > 0:
            self._sink_keys_left_total.labels(datasource).inc(count)

    def inc_sink_error(self, sink: str, operation: str) -> None:
        self._sink_errors_total.labels(sink, operation).inc()
        if sink == "mongo":
            self.inc_mongo_error(operation)

    def inc_sink_not_rolled_back(self, sink: str) -> None:
        self._sink_not_rolled_back_total.labels(sink).inc()

    # ── MongoDB methods ───────────────────────────────────────────────────────

    def observe_mongo_write(self, sync_mode: str, seconds: float) -> None:
        self._mongo_write_duration_seconds.labels(sync_mode).observe(seconds)

    def inc_mongo_written(self, datasource: str, sync_mode: str, count: int) -> None:
        if count > 0:
            self._mongo_documents_written_total.labels(datasource, sync_mode).inc(count)

    def inc_mongo_pruned(self, datasource: str, count: int) -> None:
        if count > 0:
            self._mongo_documents_pruned_total.labels(datasource).inc(count)

    def inc_mongo_error(self, operation: str) -> None:
        self._mongo_errors_total.labels(operation).inc()

    # ── gRPC methods ──────────────────────────────────────────────────────────

    def inc_grpc_request(self, rpc_method: str, status: str) -> None:
        self._grpc_requests_total.labels(rpc_method, status).inc()

    def observe_grpc_duration(self, rpc_method: str, seconds: float) -> None:
        self._grpc_request_duration_seconds.labels(rpc_method).observe(seconds)

    # ── Schema registry methods ───────────────────────────────────────────────

    def inc_schema_op(self, operation: str, outcome: str) -> None:
        self._schema_operations_total.labels(operation, outcome).inc()

    def observe_schema_clone(self, tenant_id: str, seconds: float) -> None:
        self._schema_clone_duration_seconds.labels(tenant_id).observe(seconds)

    # ── Git extractor methods ─────────────────────────────────────────────────

    def observe_git_fetch(self, outcome: str, seconds: float) -> None:
        self._git_fetch_duration_seconds.labels(outcome).observe(seconds)

    # ── Build info ────────────────────────────────────────────────────────────

    def set_build_info(self, version: str, commit: str, python_version: str) -> None:
        self._build_info.labels(version, commit, python_version).set(1)

    # ── /metrics endpoint helper ──────────────────────────────────────────────

    def generate_latest(self) -> bytes:
        """Return the current metrics in text exposition format."""
        from prometheus_client import generate_latest
        return generate_latest(self._registry)

    def generate_latest_openmetrics(self) -> bytes:
        """Return metrics in OpenMetrics format."""
        from prometheus_client.openmetrics.exposition import generate_latest as om_latest
        return om_latest(self._registry)
