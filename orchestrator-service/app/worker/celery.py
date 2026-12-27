"""
app/worker/celery.py
─────────────────────
Celery application.

Start worker (how many syncs it runs at once comes from config.cue, the environment or a flag):
    python -m app.worker

Start the scheduler (the Git poll; one per deployment):
    python -m app.scheduler
"""
from __future__ import annotations

import logging
from datetime import timedelta

from celery import Celery
from celery.signals import task_failure
from kombu import Queue

from app.config import settings
from app.worker.options import DEFAULT_MAX_TASKS_PER_CHILD

_dlq_logger = logging.getLogger(__name__)


def poll_schedule(interval: float) -> dict:
    """The one periodic task, the Git poll, every *interval* seconds; nothing when it is 0. A pass nobody took before
    the next one is due is dropped, so a stopped worker does not come back to a queue of them."""
    if not interval:
        return {}
    return {"git-poll": {
        "task":     "app.tasks.git_poll.git_poll_task",
        "schedule": timedelta(seconds=interval),
        "kwargs":   {"interval": interval},
        "options":  {"expires": interval},
    }}


celery = Celery(
    "orchestrator",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.tasks.etl",
        "app.tasks.git_poll",
    ],
)

celery.conf.update(
    # serialisation
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # timeouts — soft limit raises SoftTimeLimitExceeded (handled in task)
    #             hard limit force-kills the process
    task_soft_time_limit=300,
    task_time_limit=600,
    result_expires=3600,

    # reliability — tasks survive worker crash or redeployment
    task_acks_late=True,
    task_reject_on_worker_lost=True,

    # routing
    task_routes={
        "app.tasks.etl.process_webhook_task": {"queue": "webhooks"},
        "app.tasks.etl.refresh_schema_task":  {"queue": "schema"},
        "app.tasks.etl.sync_all_task":        {"queue": "sync"},
        "app.tasks.git_poll.git_poll_task":   {"queue": "sync"},
    },

    # What the scheduler (app/scheduler) queues. Drift is healed by the watcher, which dispatches sync_all_task.
    beat_schedule=poll_schedule(settings.GIT_POLL_INTERVAL_SECONDS),

    broker_connection_timeout=5,

    # A Redis Sentinel (sentinel:// URLs) names its master here; Celery follows a failover with it.
    **({"broker_transport_options": {"master_name": settings.CELERY_SENTINEL_MASTER}}
       if settings.CELERY_BROKER_URL.startswith("sentinel://") else {}),
    **({"result_backend_transport_options": {"master_name": settings.CELERY_BACKEND_SENTINEL_MASTER
                                             or settings.CELERY_SENTINEL_MASTER}}
       if settings.CELERY_RESULT_BACKEND.startswith("sentinel://") else {}),

    # observability
    worker_send_task_events=True,
    task_send_sent_event=True,

    # worker hygiene — restart after N tasks to prevent memory growth. `python -m app.worker` sets the
    # operator's own value (workers.max_tasks_per_child, VARTRACK_WORKER_MAX_TASKS_PER_CHILD); this is
    # what a worker started by `celery ... worker` itself runs with.
    worker_max_tasks_per_child=DEFAULT_MAX_TASKS_PER_CHILD,
    # prefetch=1 ensures fair distribution; no worker hogs the queue
    worker_prefetch_multiplier=1,

    task_queues=[
        Queue("webhooks"),
        Queue("sync"),
        Queue("schema"),
        # Dead-letter queue — tasks that exhaust retries land here. No worker
        # consumes it: dead letters wait for an operator to inspect or replay.
        Queue("dlq"),
    ],
    task_default_queue="webhooks",
)

# Initialise monitoring and connect Celery signal hooks for task metrics.
# Done here (after `celery` is constructed) so signals are active in both
# the worker process and the beat process.
try:
    from app.monitoring import init as monitoring_init
    monitoring_init(
        version=settings.APP_VERSION,
        commit=settings.GIT_COMMIT,
    )
except Exception:
    _dlq_logger.warning("monitoring: init failed in celery worker — metrics unavailable", exc_info=True)


# A new pool process loads the tenants' schemas before it takes its first sync (app/worker/warm.py).
# Only a worker's pool processes send this signal: the API and beat never run it.
from app.worker import warm as _warm  # noqa: E402

_warm.connect()


@task_failure.connect
def _route_to_dlq(
    sender=None, task_id=None, exception=None,
    args=None, kwargs=None, traceback=None, einfo=None, **kw
):
    """
    Move a permanently-failed task to the dead-letter queue.

    Celery's task_failure signal fires every time a task raises an unhandled
    exception.  We only route to the DLQ when retries are exhausted (i.e. the
    task has no remaining retries) so normal retry-eligible failures are not
    prematurely DLQ-ed.

    Preserves the original args/kwargs so operators can replay failed tasks
    manually via `celery call` or a management command.
    """
    try:
        if sender is None:
            return
        max_retries = getattr(sender, "max_retries", None)
        request     = getattr(sender, "request", None)
        retries     = getattr(request, "retries", 0) if request else 0
        # Only DLQ when all retries are exhausted (or task has no retry policy)
        if max_retries is not None and retries < max_retries:
            return
        # A dead letter that failed again stays dead: re-sending it would loop
        # forever if anything consumes the DLQ.
        delivery = getattr(request, "delivery_info", None) or {}
        if delivery.get("routing_key") == "dlq":
            _dlq_logger.error("Task %s[%s] failed again from the DLQ: %s — not re-queued",
                              getattr(sender, "name", sender), task_id, exception)
            return
        _dlq_logger.error(
            "Task %s[%s] permanently failed after %d retries: %s — routing to DLQ",
            getattr(sender, "name", sender), task_id, retries, exception,
        )
        from celery import current_app
        current_app.send_task(
            getattr(sender, "name", str(sender)),
            args=args or [],
            kwargs=kwargs or {},
            queue="dlq",
        )
    except Exception:
        _dlq_logger.exception("DLQ routing failed for task_id=%s", task_id)
