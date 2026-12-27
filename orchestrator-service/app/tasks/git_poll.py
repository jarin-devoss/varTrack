"""
app/tasks/git_poll.py
──────────────────────
The Git poll as a task: queued by the scheduler every GIT_POLL_INTERVAL, run by a worker (app/pipeline/git_poll.py).
"""
from __future__ import annotations

import logging
import time

from app.pipeline import git_poll, pending_syncs
from app.tasks.etl import process_webhook_task
from app.ui.ledger import TRIGGER_HEADER
from app.worker.celery import celery

logger = logging.getLogger(__name__)


def _dispatch(head: git_poll.Head, sha: str) -> None:
    pending_syncs.queue_push(
        process_webhook_task,
        kwargs={
            "platform":    head.platform,
            "datasource":  head.datasource,
            "raw_payload": git_poll.push_payload(head.repo_url, head.branch, sha),
            "headers":     {TRIGGER_HEADER: "git_poll"},
            "received_at": time.time(),
            "queued_at":   time.time(),
            "rule_config": head.rule,
            "tenant_id":   head.tenant,
            "dry_run":     False,
        },
        queue="webhooks",
    )


@celery.task(name="app.tasks.git_poll.git_poll_task", ignore_result=True, acks_late=True)
def git_poll_task(interval: float) -> None:
    """One pass of the Git poll, unless this interval's has run."""
    if not git_poll.claim(interval):
        logger.info("git poll: a pass already ran this interval (a second scheduler?)")
        return
    started = time.perf_counter()
    try:
        summary = git_poll.run(interval, _dispatch)
    except Exception:
        _observe("failed", time.perf_counter() - started)
        raise
    seconds = time.perf_counter() - started
    git_poll.said_it_ran(interval)
    logger.info("git poll: %d repositories, %d branches; %d behind, %d syncs queued, %d failed heads held back, "
                "%d errors; %.0f ms", summary.repositories, summary.branches, summary.behind, summary.queued,
                summary.held, summary.errors, seconds * 1000)
    _observe("errors" if summary.errors else "ok", seconds)


def _observe(outcome: str, seconds: float) -> None:
    try:
        from app.monitoring import get_metrics

        if (metrics := get_metrics()) is not None:
            metrics.observe_git_poll(outcome, seconds)
    except Exception:
        logger.debug("git poll: the pass could not be counted", exc_info=True)
