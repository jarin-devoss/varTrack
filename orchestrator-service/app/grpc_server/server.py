"""
app/grpc_server/server.py

gRPC server that implements the vartrack.v1.Orchestrator service, plus the
Watcher service and the CLI service (app.grpc_server.cli_servicer).

Receives webhooks from the Go gateway, dispatches Celery ETL tasks,
and returns task IDs.  Task status is retrievable via GetWebhookTask.

The server is intentionally thin — all business logic lives in Celery tasks.
"""
from __future__ import annotations

import logging
import os
import time
from concurrent import futures
from typing import Any, Optional


def _m():
    try:
        from app.monitoring import get_metrics
        return get_metrics()
    except Exception:
        return None

try:
    import grpc
    from grpc import ServicerContext
    GRPC_AVAILABLE = True
except ImportError:
    GRPC_AVAILABLE = False
    grpc = None  # type: ignore

logger = logging.getLogger(__name__)

# Proto-generated stubs are expected to be on the Python path (installed as a package
# or added via PYTHONPATH). If not generated yet, the module degrades gracefully.
try:
    from vartrack.v1.services import webhook_pb2, webhook_pb2_grpc  # type: ignore
    PROTO_AVAILABLE = True
except ImportError:
    PROTO_AVAILABLE = False
    logger.warning(
        "Proto stubs not found — gRPC server will not start. "
        "Generate with: buf generate"
    )


class OrchestratorServicer:
    """
    Implements vartrack.v1.Orchestrator.

    The two primary RPCs:
      ProcessWebhook       – dispatches process_webhook_task
      ProcessPush          – dispatches process_webhook_task for every rule that reads the pushed repository
      ProcessSchemaWebhook – dispatches refresh_schema_task
      GetWebhookTask       – queries Celery backend for task state
      Ping                 – liveness check
    """

    def __init__(self, rule_registry: "dict | Any | None" = None, platform_rules: Optional[Any] = None) -> None:
        """
        rule_registry: optional callable/object that resolves rule_config from
        (platform, datasource).  In production this is loaded from the CUE
        bundle; in tests a dict works fine.

        platform_rules: optional callable returning every rule of a platform, for ProcessPush (a push names no
        rule). Defaults to the rules the registered tenants and config.cue hold.
        """
        self._rule_registry = rule_registry or {}
        self._platform_rules = platform_rules

    # ------------------------------------------------------------------
    # ProcessWebhook
    # ------------------------------------------------------------------

    def ProcessWebhook(self, request, context: "ServicerContext"):
        from app.tasks.etl import process_webhook_task
        from app.monitoring.tracer import start_grpc_span

        logger.info(
            "ProcessWebhook: platform=%s datasource=%s",
            request.platform, request.rule,
        )

        _t0 = time.perf_counter()
        span = start_grpc_span("ProcessWebhook")

        # The grant says which platform and datasource the gateway authorised;
        # a call for anything else is refused.
        from app.api import tokens
        grant = tokens.current_grant()
        if grant is not None and (
            (grant.platform and grant.platform != request.platform)
            or (grant.datasource and grant.datasource != request.rule)
        ):
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details("the grant was issued for another platform or datasource")
            span.set_attr("error", "grant_mismatch").end()
            return _empty_webhook_response()

        rule_config = self._resolve_rule(request.platform, request.rule)
        if rule_config is not None:
            # The payload is the sender's claim; the rule is the operator's decision.
            import json
            from app.pipeline.repo_scope import RepositoryNotAllowed, check_repository
            try:
                check_repository(rule_config, json.loads(request.raw_payload))
            except RepositoryNotAllowed as exc:
                logger.warning("ProcessWebhook refused platform=%s datasource=%s: %s",
                               request.platform, request.rule, exc)
                context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                context.set_details(str(exc))
                span.set_attr("error", "repository_not_allowed").end()
                return _empty_webhook_response()
            except ValueError:
                pass    # not JSON: the task reports it
        if rule_config is None:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details(
                f"No rule configured for platform={request.platform} "
                f"datasource={request.rule}"
            )
            span.set_attr("error", "no_rule").end()
            m = _m()
            if m:
                try:
                    m.inc_grpc_request("ProcessWebhook", "NOT_FOUND")
                    m.observe_grpc_duration("ProcessWebhook", time.perf_counter() - _t0)
                except Exception:
                    pass
            return _empty_webhook_response()

        # The tenant of a push is the one whose repositories it came from: not a header, not a
        # field of the payload, and not whoever the rule's first tenant happens to be.
        import json
        from app import tenants
        from app.pipeline.repo_scope import pushed_repositories
        try:
            pushed = pushed_repositories(json.loads(request.raw_payload))
        except ValueError:
            pushed = []
        tenant = tenants.tenant_of_push(rule_config, pushed)
        if tenant is None:
            logger.warning("ProcessWebhook refused platform=%s datasource=%s: no tenant owns %s",
                           request.platform, request.rule, ", ".join(pushed) or "the repository")
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(f"no declared tenant owns {', '.join(pushed) or 'the repository this push names'}")
            span.set_attr("error", "no_tenant").end()
            return _empty_webhook_response()

        task = process_webhook_task.apply_async(
            kwargs={
                "platform": request.platform,
                "datasource": request.rule,
                "raw_payload": request.raw_payload,
                "headers": dict(request.headers),
                "received_at": _proto_ts_to_float(request.received_at),
                "queued_at": time.time(),
                "rule_config": rule_config,
                "tenant_id": tenant,
            },
            queue="webhooks",
        )
        # So a Git poll that runs while this waits in the queue does not take the push for a lost one.
        from app.pipeline import push_attempts
        push_attempts.accepted(tenant=tenant, datasource=request.rule, platform=request.platform,
                               rule_config=rule_config, raw_payload=request.raw_payload)

        span.set_attr("task_id", task.id).end()
        m = _m()
        if m:
            try:
                m.inc_grpc_request("ProcessWebhook", "OK")
                m.observe_grpc_duration("ProcessWebhook", time.perf_counter() - _t0)
            except Exception:
                pass

        logger.info("Dispatched process_webhook_task id=%s", task.id)
        return _webhook_response(task_id=task.id, message="accepted")

    # ------------------------------------------------------------------
    # ProcessPush
    # ------------------------------------------------------------------

    def ProcessPush(self, request, context: "ServicerContext"):
        """A push as its platform delivered it, with no rule named: one sync is queued for every rule of the
        platform that reads the repository the push names, for the tenant that owns it.

        The payload is the sender's claim, the rules are the operator's decision: a rule whose repositories do
        not cover the pushed one is not queued, and neither is one whose tenants own none of it. A push nobody
        reads is answered, not refused: the gateway tells its sender "no rule reads it"."""
        import json
        from app import tenants
        from app.api import tokens
        from app.pipeline import push_attempts
        from app.pipeline.renamed_options import with_current_names
        from app.pipeline.repo_scope import pushed_repositories, reads_repository
        from app.pipeline.rule_layers import rule_name
        from app.monitoring.tracer import start_grpc_span
        from app.tasks.etl import process_webhook_task

        logger.info("ProcessPush: platform=%s", request.platform)
        _t0 = time.perf_counter()
        span = start_grpc_span("ProcessPush")

        # The grant names the platform the gateway verified the delivery with, and no datasource.
        grant = tokens.current_grant()
        if grant is not None and ((grant.platform and grant.platform != request.platform) or grant.datasource):
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details("the grant was issued for another platform, or for one rule")
            span.set_attr("error", "grant_mismatch").end()
            return _push_response([], "grant mismatch")

        try:
            payload = json.loads(request.raw_payload)
        except ValueError:
            payload = None    # not JSON: nothing in it names a repository, so no rule reads it
        pushed = pushed_repositories(payload)
        repository = ", ".join(pushed) or "the repository this push names"

        if self._platform_rules is not None:
            candidates = self._platform_rules(request.platform)
        else:
            from app.pipeline.schema_utils import rules_on_platform
            candidates = rules_on_platform(request.platform)

        queued: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for candidate in candidates:
            rule_config = with_current_names(candidate)
            if rule_config is None or not reads_repository(rule_config, payload):
                continue
            tenant = tenants.tenant_of_push(rule_config, pushed)
            if tenant is None:
                logger.warning("ProcessPush: no declared tenant owns %s for the %s rule on %s",
                               repository, rule_name(rule_config), request.platform)
                continue
            name = rule_name(rule_config)
            if (name, tenant) in seen:
                continue
            seen.add((name, tenant))
            task = process_webhook_task.apply_async(
                kwargs={
                    "platform": request.platform,
                    "datasource": name,
                    "raw_payload": request.raw_payload,
                    "headers": dict(request.headers),
                    "received_at": _proto_ts_to_float(request.received_at),
                    "queued_at": time.time(),
                    "rule_config": rule_config,
                    "tenant_id": tenant,
                },
                queue="webhooks",
            )
            # So a Git poll that runs while this waits in the queue does not take the push for a lost one.
            push_attempts.accepted(tenant=tenant, datasource=name, platform=request.platform,
                                   rule_config=rule_config, raw_payload=request.raw_payload)
            queued.append((name, tenant, task.id))

        span.set_attr("queued", len(queued)).end()
        m = _m()
        if m:
            try:
                m.inc_grpc_request("ProcessPush", "OK")
                m.observe_grpc_duration("ProcessPush", time.perf_counter() - _t0)
            except Exception:
                pass
        if not queued:
            logger.info("ProcessPush: no rule on %s reads %s", request.platform, repository)
            return _push_response([], f"no rule reads {repository}")
        logger.info("ProcessPush: queued %d sync(s) for %s on %s", len(queued), repository, request.platform)
        return _push_response(queued, f"accepted: {len(queued)} sync(s) queued")

    # ------------------------------------------------------------------
    # ProcessSchemaWebhook
    # ------------------------------------------------------------------

    def ProcessSchemaWebhook(self, request, context: "ServicerContext"):
        from app.tasks.etl import refresh_schema_task

        logger.info(
            "ProcessSchemaWebhook: platform=%s repo=%s branch=%s",
            request.platform, request.repo, request.branch,
        )

        # The push says which repository it came from; the tenant is whoever registered that
        # repository as their schema repository, and a repository nobody registered is not one.
        from app.schema_registry.manager import get_schema_manager
        tenant = get_schema_manager().tenant_for_repo(request.repo)
        if tenant is None:
            logger.warning("ProcessSchemaWebhook refused: %s is no tenant's schema repository", request.repo)
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details(f"{request.repo} is not a registered schema repository")
            return _schema_response(task_id="", message="not a registered schema repository")

        task = refresh_schema_task.apply_async(
            kwargs={
                "platform": request.platform,
                "repo": request.repo,
                "branch": request.branch,
                "raw_payload": request.raw_payload,
                "headers": dict(request.headers),
                "tenant_id": tenant,
            },
            queue="schema",
        )

        logger.info("Dispatched refresh_schema_task id=%s", task.id)
        return _schema_response(task_id=task.id, message="schema accepted")

    # ------------------------------------------------------------------
    # GetWebhookTask
    # ------------------------------------------------------------------

    def GetWebhookTask(self, request, context: "ServicerContext"):
        """Query Celery backend for task state."""
        from celery.result import AsyncResult
        from app.worker.celery import celery

        result = AsyncResult(request.task_id, app=celery)
        state = _celery_state_to_proto(result.state)
        message = ""
        if result.state == "FAILURE":
            message = str(result.result)
        elif result.state == "SUCCESS" and isinstance(result.result, dict):
            message = result.result.get("message", "")

        return _task_response(
            task_id=request.task_id,
            state=state,
            message=message,
        )

    # ------------------------------------------------------------------
    # Ping
    # ------------------------------------------------------------------

    def Ping(self, request, context: "ServicerContext"):
        if PROTO_AVAILABLE:
            from google.protobuf import empty_pb2
            return empty_pb2.Empty()
        return None

    # ------------------------------------------------------------------
    # SyncRule  (called by watcher-service after drift detection)
    # ------------------------------------------------------------------

    def SyncRule(self, request, context: "ServicerContext"):
        """
        Enqueue a Celery sync_all_task for the given datasource/tenant.
        Returns immediately with the task_id; the watcher polls separately.
        """
        from app.tasks.etl import sync_all_task

        tenant_id = request.tenant or None
        logger.info(
            "SyncRule: datasource=%s platform=%s tenant=%s reason=%s",
            request.rule, request.platform, tenant_id, request.reason,
        )

        task = sync_all_task.apply_async(
            kwargs={
                "rules":      [],       # loader resolves from CUE bundle at runtime
                "tenant_id":  tenant_id,
                "datasource": request.rule or None,
                "platform":   request.platform or None,
            },
            queue="sync",
        )

        logger.info("SyncRule: enqueued sync_all_task id=%s", task.id)
        return _sync_response(task_id=task.id, status="accepted")

    # ------------------------------------------------------------------
    # CheckRule  (called by watcher-service before healing)
    # ------------------------------------------------------------------

    def CheckRule(self, request, context: "ServicerContext"):
        """
        Compare a datasource's live state with the desired state from Git.
        The watcher sees any write as a change; this tells it whether the
        change is drift or a sync varTrack just made.
        """
        from app.ui.drift import check_datasource

        status, drifted, message = check_datasource(request.rule, request.platform, request.tenant)
        logger.info("CheckRule: datasource=%s status=%s %s", request.rule, status, message)
        return _check_response(status, drifted, message)

    # ------------------------------------------------------------------
    # ListWatchTargets  (called by watcher-service on every poll)
    # ------------------------------------------------------------------

    def ListWatchTargets(self, request, context: "ServicerContext"):
        """
        The rules the watcher keeps in sync: self_heal on and not suspended.
        The watcher does not read config.cue, bundle.json or vartrack.json;
        this is the one place those are layered, so it asks here, every poll.
        """
        from vartrack.v1.services import watcher_pb2  # type: ignore
        from app.ui.drift import watch_targets
        from app.pipeline.rule_layers import rule_name

        targets = watch_targets()
        logger.debug("ListWatchTargets: %d target(s)", len(targets))
        return watcher_pb2.ListWatchTargetsResponse(targets=[
            watcher_pb2.WatchTarget(
                platform=str(rule.get("platform", "")),
                rule=rule_name(rule),
                tenant_id=tid,
            )
            for tid, rule in targets
        ])

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_rule(self, platform: str, datasource: str) -> Optional[dict]:
        """Resolve rule_config from registry. Supports dict or callable."""
        from app.pipeline.renamed_options import with_current_names

        if callable(self._rule_registry):
            return with_current_names(self._rule_registry(platform, datasource))
        key = f"{platform}:{datasource}"
        return with_current_names(self._rule_registry.get(key) or self._rule_registry.get(datasource))


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------

def create_server(
    port: int = 50051,
    max_workers: int = 10,
    rule_registry: Optional[dict] = None,
) -> Optional[object]:
    """
    Create and return a gRPC server.
    Returns None if gRPC or proto stubs are not available.
    """
    if not GRPC_AVAILABLE:
        logger.error("grpcio not installed — cannot start gRPC server")
        return None
    if not PROTO_AVAILABLE:
        logger.error("Proto stubs missing — cannot start gRPC server")
        return None

    # OTel gRPC server interceptor: extracts W3C TraceContext from inbound gRPC
    # metadata so orchestrator spans become children of the gateway's spans.
    interceptors = []
    # First in line: a call without a valid grant never reaches anything else.
    from app.grpc_server.auth_interceptor import DependencyInterceptor, GrantInterceptor
    interceptors.append(GrantInterceptor())
    interceptors.append(DependencyInterceptor())
    try:
        from opentelemetry.instrumentation.grpc import server_interceptor as otel_server_interceptor
        interceptors.append(otel_server_interceptor())
        logger.info("otelgrpc: server interceptor installed")
    except Exception as e:
        logger.warning("otelgrpc: server interceptor unavailable (%s) — spans will be unlinked", e)

    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        interceptors=interceptors,
        options=[
            ("grpc.max_receive_message_length", 10 * 1024 * 1024),  # 10 MB
            ("grpc.max_send_message_length", 10 * 1024 * 1024),
            ("grpc.keepalive_time_ms", 20_000),
            ("grpc.keepalive_timeout_ms", 5_000),
        ],
    )

    webhook_pb2_grpc.add_OrchestratorServicer_to_server(
        OrchestratorServicer(rule_registry), server
    )

    # Register the Watcher service (watcher-service → orchestrator self-heal RPC).
    try:
        from vartrack.v1.services import watcher_pb2_grpc  # type: ignore
        watcher_pb2_grpc.add_WatcherServicer_to_server(
            OrchestratorServicer(rule_registry), server
        )
    except ImportError:
        logger.warning("watcher proto stubs not found — SyncRule RPC unavailable; run: buf generate && pip install -e .")

    # Register the CLI service (gateway → orchestrator for vt / the UI Playground).
    from app.grpc_server.cli_servicer import CLI_PROTO_AVAILABLE, CLIServicer
    if CLI_PROTO_AVAILABLE:
        from vartrack.v1.services import cli_pb2_grpc  # type: ignore
        cli_pb2_grpc.add_CLIServiceServicer_to_server(CLIServicer(), server)
    else:
        logger.warning("cli proto stubs not found — CLIService unavailable; run: buf generate")

    # Use mTLS credentials when MTLS_ENABLED=true, otherwise insecure.
    # Insecure is the default so local dev and unit tests need no certs.
    try:
        from app.tls import build_grpc_server_credentials
        creds = build_grpc_server_credentials()
    except Exception:
        creds = None

    if creds is not None:
        server.add_secure_port(f"[::]:{port}", creds)
    else:
        server.add_insecure_port(f"[::]:{port}")

    return server


def run_server(port: int = 50051, max_workers: int = 10, rule_registry=None) -> None:
    """Blocking call: start the gRPC server and wait for termination."""
    import signal

    port = int(os.environ.get("GRPC_PORT", port))
    server = create_server(port=port, max_workers=max_workers, rule_registry=rule_registry)
    if server is None:
        logger.error("Server creation failed")
        return

    server.start()
    logger.info("gRPC Orchestrator server listening on :%d", port)

    # Signal handlers can only be set from the main thread.
    # When run_server runs in a daemon thread (the normal case), skip them —
    # uvicorn handles SIGTERM/SIGINT in the main thread and the daemon thread
    # is reaped automatically on process exit.
    import threading
    if threading.current_thread() is threading.main_thread():
        import signal

        def _stop(signum, frame):
            logger.info("Received signal %d, shutting down gRPC server", signum)
            server.stop(grace=10)

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

    server.wait_for_termination()


# ---------------------------------------------------------------------------
# Proto response builders (gracefully degrade when stubs missing)
# ---------------------------------------------------------------------------

def _empty_webhook_response():
    if PROTO_AVAILABLE:
        return webhook_pb2.ProcessWebhookResponse(task_id="", message="not_found")
    return type("R", (), {"task_id": "", "message": "not_found"})()


def _webhook_response(task_id: str, message: str):
    if PROTO_AVAILABLE:
        return webhook_pb2.ProcessWebhookResponse(task_id=task_id, message=message)
    return type("R", (), {"task_id": task_id, "message": message})()


def _push_response(queued: "list[tuple[str, str, str]]", message: str):
    if PROTO_AVAILABLE:
        return webhook_pb2.ProcessPushResponse(
            queued=[webhook_pb2.QueuedSync(rule=rule, tenant_id=tenant, task_id=task_id)
                    for rule, tenant, task_id in queued],
            message=message,
        )
    return type("R", (), {"queued": queued, "message": message})()


def _schema_response(task_id: str, message: str):
    if PROTO_AVAILABLE:
        return webhook_pb2.ProcessSchemaWebhookResponse(task_id=task_id, message=message)
    return type("R", (), {"task_id": task_id, "message": message})()


def _task_response(task_id: str, state: int, message: str):
    if PROTO_AVAILABLE:
        return webhook_pb2.WebhookTask(task_id=task_id, state=state, message=message)
    return type("R", (), {"task_id": task_id, "state": state, "message": message})()


def _proto_ts_to_float(ts) -> float:
    try:
        return ts.seconds + ts.nanos / 1e9
    except Exception:
        return time.time()


def _sync_response(task_id: str, status: str):
    if PROTO_AVAILABLE:
        try:
            from vartrack.v1.services import watcher_pb2  # type: ignore
            return watcher_pb2.SyncRuleResponse(task_id=task_id, status=status)
        except ImportError:
            pass
    return type("R", (), {"task_id": task_id, "status": status})()


def _check_response(status: str, drifted: list[str], message: str):
    from vartrack.v1.services import watcher_pb2  # type: ignore
    resp = watcher_pb2.CheckRuleResponse
    codes = {
        "in_sync": resp.STATUS_IN_SYNC,
        "drifted": resp.STATUS_DRIFTED,
        "syncing": resp.STATUS_SYNCING,
        "unknown": resp.STATUS_UNKNOWN,
    }
    return resp(status=codes.get(status, resp.STATUS_UNKNOWN), drifted=drifted, message=message)


def _celery_state_to_proto(state: str) -> int:
    """Map Celery task state string to TaskState proto enum int."""
    mapping = {
        "PENDING":  1,  # TASK_STATE_PENDING
        "STARTED":  2,  # TASK_STATE_RUNNING
        "SUCCESS":  3,  # TASK_STATE_SUCCEEDED
        "FAILURE":  4,  # TASK_STATE_FAILED
        "RETRY":    5,  # TASK_STATE_RETRYING
        "REVOKED":  4,
    }
    return mapping.get(state, 0)
