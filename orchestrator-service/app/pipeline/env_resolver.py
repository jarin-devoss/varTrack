"""
app/pipeline/env_resolver.py
──────────────────────────────
Centralised environment resolution.

Priority order (first match wins):
  1. branch_map[branch]          explicit mapping
  2. file_path_map               the env whose file is the pushed one ({env: path})
  3. branch_as_env               branch name IS the env
  4. pr_as_env                   "pr-{number}"
  5. tag_as_env                  tag name IS the env

When none of them matches there is no environment: the push feeds nothing of this rule and is skipped, not written
somewhere nobody named (resolve returns None). A rule that names no environment strategy at all is refused when it
is loaded (rule_layers.refusal).

pr_as_env — how pr_number is resolved
──────────────────────────────────────
PR webhook events (opened, synchronize, reopened) carry pr_number in the
payload and also call pr_branch_cache.register(branch, pr_number).

Plain branch push events do NOT carry pr_number.  But if the branch
belongs to an open PR, we still want env = "pr-{number}".

The fix: when pr_as_env is true and pr_number is None (plain push), we
consult the PRBranchCache.  If the branch is registered there, we get the
PR number and produce the correct env.  If not, we fall through normally.

Flow for a push to "feature/login" (branch has open PR #42):

  PR opened event (earlier):
    webhook_router.handle_pr_event()
      → pr_branch_cache.register("feature/login", "42")

  Push event (now):
    env_resolver.resolve(
        branch="feature/login",
        pr_number=None,           ← not in push payload
        pr_as_env=True,
    )
      → pr_number is None
      → check cache: lookup("feature/login") → "42"
      → env = "pr-42"            ✓  sink updates the PR environment

  PR merged (later):
    webhook_router.handle_pr_event()
      → pr_branch_cache.evict("feature/login")

  Push to feature/login after merge:
    → lookup("feature/login") → None
    → falls through to branch_as_env, and then to no environment
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


_warned: set[str] = set()


def _warn_once(message: str, *args: object) -> None:
    text = message % args
    if text not in _warned:
        _warned.add(text)
        logger.warning(text)


def heal_branches(rule: dict) -> list[str]:
    """The branches self-heal re-syncs for *rule*: every branch its branch_map names, else the rule's own
    branch ("main" when it names none). The gateway's permission engine reads the same branch for an
    environment no branch_map entry names (gateway-service/internal/authz.branchFor); the table in its
    testdata/branch_for.json holds the cases, and tests/unit/test_branch_for_contract.py checks this against it."""
    branches = list((rule.get("branch_map") or {}).keys())
    return list(dict.fromkeys(branches)) or [str(rule.get("branch") or "main")]


def several_environments(rule: dict) -> bool:
    """Whether *rule* can feed more than one environment: it names two, or takes them from git (any branch, tag or
    pull request). What a sink that keeps one object per environment asks before it lets them share one."""
    if rule.get("branch_as_env") or rule.get("pr_as_env") or rule.get("tag_as_env"):
        return True
    named = {str(v) for v in (rule.get("branch_map") or {}).values()}
    named.update(str(k) for k in (rule.get("file_path_map") or {}))
    return len(named) > 1


def resolve(
    branch: str | None = None,
    file_path: str | None = None,
    pr_number: str | None = None,
    tag: str | None = None,
    branch_map: dict[str, str] | None = None,
    file_path_map: dict[str, str] | None = None,
    branch_as_env: bool = False,
    pr_as_env: bool = False,
    tag_as_env: bool = False,
) -> str | None:
    """
    Resolve the environment string from git event metadata and rule config.

    Returns
    -------
    str — the environment; None when nothing names one (the push feeds no environment of the rule).
    """
    branch_map    = branch_map    or {}
    file_path_map = file_path_map or {}

    # 1. Explicit branch → env mapping
    if branch and branch in branch_map:
        env = branch_map[branch]
        logger.debug("env_resolve via=branch_map branch=%s env=%s", branch, env)
        return env

    # 2. The env whose file this is. file_path_map is {env: path}, the direction rule.proto
    # declares and the file collector, `vt sync --revision` and the web UI read it in.
    if file_path:
        for env, path in sorted(file_path_map.items()):
            if path == file_path:
                logger.debug("env_resolve via=file_path_map path=%s env=%s", file_path, env)
                return env
        if file_path in file_path_map:
            _warn_once("file_path_map has %r as a key, so it looks written {path: env}. It is {env: path}: "
                       "write {%r: %r}. The push resolves by the other rules until it is changed.",
                       file_path, file_path_map[file_path], file_path)

    # 3. branch_as_env — branch name itself is the env
    if branch_as_env and branch:
        logger.debug("env_resolve via=branch_as_env branch=%s", branch)
        return branch

    # 4. pr_as_env — "pr-{number}"
    #
    # Two sources for pr_number:
    #   a) Directly in the payload (PR webhook events: opened, synchronize, reopened)
    #   b) PRBranchCache lookup (plain push events to a branch that has an open PR)
    #
    # (b) is the key fix: without it, a plain push to a branch that already has
    # an open PR would fall through and miss the PR environment.
    if pr_as_env:
        effective_pr = pr_number

        if effective_pr is None and branch:
            # Plain push event — check if this branch belongs to an open PR.
            from app.pipeline.pr_branch_cache import get_cache
            effective_pr = get_cache().lookup(branch)
            if effective_pr:
                logger.debug(
                    "env_resolve via=pr_cache branch=%s pr=%s",
                    branch, effective_pr,
                )

        if effective_pr:
            env = f"pr-{effective_pr}"
            logger.debug("env_resolve via=pr_as_env pr=%s env=%s", effective_pr, env)
            return env

    # 5. tag_as_env — tag name is the env
    if tag_as_env and tag:
        env = tag.removeprefix("refs/tags/")
        logger.debug("env_resolve via=tag_as_env tag=%s env=%s", tag, env)
        return env

    # 6. Nothing names an environment: the push feeds none of this rule's environments.
    logger.debug("env_resolve via=none branch=%s", branch)
    return None
