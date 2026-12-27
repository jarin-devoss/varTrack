"""
app/pipeline/newest_commit.py
──────────────────────────────
A push to a branch applies the branch's newest commit.

A webhook says which commit was pushed. By the time its sync runs, the branch may have moved on: it waited in the
queue behind other pushes, or the Git server delivered it late. Applying the pushed commit then writes a value Git
no longer holds, only for the next sync to replace it. So the Git server is asked, when the sync runs, what the
branch holds now, and that commit is the one read, written and recorded (apply_commit: NEWEST, the default).

It is only ever a step forward. A Git server whose replicas lag can answer with a commit older than the one pushed,
and then the pushed one is applied. A force push leaves no history between the two, and the branch's commit is
applied: it is what the branch holds. When the question cannot be asked, or the two commits cannot be compared,
the pushed commit is applied, and the task says why.
"""
from __future__ import annotations

import logging

from app.pipeline.models import PayloadContext
from app.utils.enums.apply_commit import applies_newest

logger = logging.getLogger(__name__)

# The syncs that answer a push: the webhook, and the Git poll that finds a push whose webhook was lost. A sync a
# person starts and the watcher's heal read the branch's head already; vt sync brings its own file.
PUSH_TRIGGERS = ("webhook", "git_poll")


def applies(ctx: PayloadContext, trigger: str, dry_run: bool) -> bool:
    """Whether this sync may apply a newer commit than it was asked for: a push to a branch (not a tag, not a pull
    request) by a rule that says so. A dry run previews the commit it names."""
    from app.utils.git.mirror import is_commit_sha

    return (trigger in PUSH_TRIGGERS
            and not dry_run
            and bool(ctx.branch) and str(ctx.ref).startswith("refs/heads/")
            and not ctx.tag and not ctx.pr_number
            and is_commit_sha(ctx.commit_sha) and set(ctx.commit_sha) != {"0"}      # all zeros: the branch was deleted
            and applies_newest(ctx.rule_config))


def start(ctx: PayloadContext, *, task_id: str, datasource: str, tenant_id: str, rule_config: dict,
          raw_payload: str) -> bool:
    """What a push's sync does first, before it asks Git anything. It stops waiting (pending_syncs.take), so a push
    from now on queues a sync of its own; when pushes were folded into it, the newest commit they named is the one
    to apply. Returns whether that commit is applied already, as the records of the sinks say: the sync then has
    nothing to do, and Git is not asked."""
    from app.pipeline import pending_syncs
    from app.utils.git.mirror import is_commit_sha

    pushed = pending_syncs.push_of(ctx.platform, rule_config, raw_payload)
    if pushed is not None:
        newest = pending_syncs.take(tenant=tenant_id, rule=datasource, repo_url=pushed[0], branch=pushed[1],
                                    task_id=task_id)
        if newest and newest != ctx.commit_sha and is_commit_sha(newest):
            logger.info("the newest push of %s was %s, the first %s", ctx.branch, newest[:12], ctx.commit_sha[:12])
            ctx.commit_sha, ctx.pushed_sha = newest, ctx.commit_sha
    return already_applied(ctx, datasource, tenant_id)


def apply_newest(ctx: PayloadContext) -> str:
    """Point *ctx* at the newest commit of its branch, keeping the pushed one in ctx.pushed_sha. Returns what the
    task should say when the newest commit could not be asked for, else ""."""
    from app.pipeline.git_credentials import credential_for
    from app.pipeline.git_extractor import GitExtractor

    pushed = ctx.commit_sha
    try:
        token = credential_for(ctx.rule_config, ctx.repo_url)
        # fresh: a remembered head can be older than the push that brought us here
        head = GitExtractor().get_commit_sha(ctx.repo_url, ctx.branch, token=token, fresh=True)
        if head == pushed or _is_behind(ctx, token, head, pushed):
            return ""
    except Exception as exc:
        logger.warning("newest commit of %s@%s could not be asked for: %s", ctx.repo_url, ctx.branch, exc)
        return f"could not ask for the newest commit of {ctx.branch}: {exc}; applied the pushed commit"
    logger.info("applying the newest commit of %s, %s (the push was %s)", ctx.branch, head[:12], pushed[:12])
    ctx.commit_sha, ctx.pushed_sha = head, ctx.pushed_sha or pushed
    _count("inc_newer_commit_applied", str(ctx.rule_config.get("datasource", "")))
    return ""


def already_applied(ctx: PayloadContext, datasource: str, tenant_id: str) -> bool:
    """Whether every file a push would write, in the environment it feeds, is already there at this commit: after a
    burst of pushes the first sync applies the newest commit, and the rest have nothing to do. Asked before the ETL,
    so they fetch no secrets, run no schema check and read no sink; stage_sync asks again inside the target lock.
    False whenever it cannot be told."""
    from app.pipeline import env_resolver, write_order
    from app.pipeline.stage_sync import place_of
    from app.schema_registry.manager import get_schema_manager

    if ctx.trigger not in PUSH_TRIGGERS or not ctx.branch or ctx.tag or ctx.pr_number:
        return False
    rule = ctx.rule_config
    files = [rule["file_name"]] if rule.get("file_name") else sorted(set((rule.get("file_path_map") or {}).values()))
    fed = 0
    try:
        schemas = get_schema_manager()
        schemas.current_schema_root(tenant_id)          # as the ETL does, before asking which commit it holds
        commit = schemas.schema_commit(tenant_id)
        version = write_order.version_of(rule, commit if isinstance(commit, str) else "")
        for file_path in files:
            env = env_resolver.resolve(
                branch=ctx.branch, file_path=file_path, pr_number=ctx.pr_number, tag=ctx.tag,
                branch_map=rule.get("branch_map", {}), file_path_map=rule.get("file_path_map", {}),
                branch_as_env=rule.get("branch_as_env", False), pr_as_env=rule.get("pr_as_env", False),
                tag_as_env=rule.get("tag_as_env", False))
            if env is None:
                continue
            if not write_order.is_applied(
                    datasource=datasource, place=place_of(datasource, rule, tenant_id, env), repo_url=ctx.repo_url,
                    file_path=file_path, commit_sha=ctx.commit_sha, env=env, version=version):
                return False
            fed += 1
    except Exception as exc:
        logger.debug("whether %s is applied could not be told (%s); syncing", ctx.commit_sha[:12], exc)
        return False
    for _ in range(fed):
        _count("inc_same_commit_skipped", datasource)
    return fed > 0


def _count(metric: str, datasource: str) -> None:
    try:
        from app.monitoring import get_metrics

        if (metrics := get_metrics()) is not None:
            getattr(metrics, metric)(datasource)
    except Exception:
        logger.debug("metric %s could not be counted", metric, exc_info=True)


def _is_behind(ctx: PayloadContext, token: "str | None", head: str, pushed: str) -> bool:
    """Whether *head*, what the Git server answered, is an older commit than *pushed*. Both are fetched into the
    mirror first; MirrorError when one cannot be."""
    from app.utils.git.mirror import get_default_mirrors

    mirrors = get_default_mirrors()
    mirrors.ensure(ctx.repo_url, token)
    for sha in (pushed, head):
        if not mirrors.has_commit(ctx.repo_url, sha):
            mirrors.fetch(ctx.repo_url, token, sha=sha, ref=ctx.ref)
    return mirrors.is_ancestor(ctx.repo_url, head, pushed)


def commit_info(ctx: PayloadContext) -> "tuple[str, str] | None":
    """(first line of the message, author) of the applied commit when the payload does not have them: a newer commit
    than the pushed one, or one the Git poll found. ("", "") when the mirror cannot say: the payload's would
    describe another commit."""
    if not ctx.pushed_sha and ctx.trigger != "git_poll":
        return None
    from app.pipeline.git_credentials import credential_for
    from app.utils.git.mirror import get_default_mirrors

    try:
        mirrors = get_default_mirrors()
        if not mirrors.has_commit(ctx.repo_url, ctx.commit_sha):
            token = credential_for(ctx.rule_config, ctx.repo_url)
            mirrors.ensure(ctx.repo_url, token)
            if not mirrors.has_commit(ctx.repo_url, ctx.commit_sha):
                mirrors.fetch(ctx.repo_url, token, sha=ctx.commit_sha, ref=ctx.ref)
        return mirrors.commit_info(ctx.repo_url, ctx.commit_sha)
    except Exception as exc:
        logger.warning("the message of %s could not be read: %s", ctx.commit_sha[:12], exc)
        return "", ""
