"""
app/api/routers/ui.py
──────────────────────
Read API for the web UI, mounted under /v1/ui.

  GET  /ui/rules                                      every rule with its environments
  GET  /ui/rules/{platform}/{datasource}              one rule
  GET  /ui/rules/{platform}/{datasource}/targets/{env}/keys
                                                      current vs desired, key by key
  GET  /ui/rules/{platform}/{datasource}/targets/{env}/compare?with_target=
                                                      two environments' databases, side by side
  GET  /ui/rules/{platform}/{name}/targets/{env}/definitions/{definition}
                                                      a view or function: Git's text, as it was made, and now
  GET  /ui/rules/{platform}/{name}/targets/{env}/history?limit=
                                                      the rows of a database's history table, with how each came to be
  DELETE /ui/rules/{platform}/{datasource}/targets/{env}   forget an environment no branch feeds ({env} may hold slashes)
  POST /ui/rules/{platform}/{datasource}/sync         re-sync environments from Git
  GET  /ui/events?rule=&limit=                        newest first
  GET  /ui/tasks?rule=&limit=                         newest first
  GET  /ui/tasks/{task_id}
  GET  /ui/bundle                                     platforms, datasources (no credentials)

Every tenant is covered at once; the tenant is shown on each rule, event and
task, not chosen. ?tenant=
(or the X-Tenant-ID header) narrows an answer to one tenant — a filter, never a
grant. A rule is identified by its tenant, platform and datasource; a rule
endpoint without ?tenant= takes the only visible tenant that has the rule and
answers 409 when several do.

With single sign-on on (UI_AUTH_PLATFORM, see app/ui/sessions.py) every
endpoint needs a session, and answers only with what the gateway's permission
engine lets the signed-in user see (app/ui/access.py): the same engine, and so
the same answers, as the CLI API. A rule, environment or task the user cannot see
answers 404 exactly like one that does not exist; a sync the engine refuses, 403
with its reason. When the engine cannot be asked, every endpoint answers 503.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app import errors
from app.pipeline import environment_compare as compare_report
from app.pipeline.rule_layers import rule_name
from app.ui import access, ledger, recorder, sessions, snapshot, views

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ui", tags=["ui"])


class SyncRequest(BaseModel):
    envs: list[str] = Field(default_factory=list)
    dryRun: bool = False
    prune: bool = False
    # A dry run started only to learn what a sync would delete (the Sync panel's list of keys): it is not listed
    # among the tasks and leaves no events. Always a dry run.
    preview: bool = False
    # "Write even if nothing changed": this one sync writes every key, whatever the rule's or the repository's
    # sync_mode says, so a Helm release gets a new revision and a Linux server runs its post-write commands.
    writeAll: bool = False


def _all_tenants() -> list[str]:
    """Every declared tenant (config.cue's `tenants`); else every tenant with a registered
    schema repository; UI_DEFAULT_TENANT (else "default") when there is none."""
    try:
        from app import tenants
        names = tenants.declared_names()
        if names:
            return sorted(names)
    except Exception:
        pass
    try:
        from app.schema_registry.manager import get_schema_manager
        ids = get_schema_manager().list_tenant_ids()
        if ids:
            return sorted(ids)
    except Exception:
        pass
    return [os.getenv("UI_DEFAULT_TENANT") or "default"]


def _tenants(request: Request, tenant: str | None = None) -> list[str]:
    """The tenants an answer covers: the one asked for (?tenant= or the
    X-Tenant-ID header), else every registered tenant. A filter, never a grant:
    what the viewer may see is decided per rule (app/ui/access.py)."""
    asked = tenant or request.headers.get("x-tenant-id")
    if asked:
        from app import tenants
        try:
            tenants.check_name(asked)
        except tenants.InvalidTenant as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not tenants.is_declared(asked):
            raise HTTPException(status_code=404, detail=f"tenant {asked!r} is not declared")
    return [asked] if asked else _all_tenants()


SCHEMA_CHECK_SECONDS = 30.0
_schema_checked_at: dict[str, float] = {}
_schema_lock = threading.Lock()


def _load_schema(mgr, tenant: str) -> None:
    try:
        mgr.get_or_clone(tenant)  # clones on first use, fetches after SCHEMA_TTL_SECONDS
    except Exception as exc:
        logger.warning("ui: schema registry for tenant=%s unavailable: %s", tenant, exc)


def _rules(tenant: str) -> list[dict]:
    from app.schema_registry.manager import get_schema_manager
    mgr = get_schema_manager()
    rules = mgr.get_all_rules(tenant)
    if not rules:
        # Nothing cloned yet: this request has to wait for it.
        _load_schema(mgr, tenant)
        return mgr.get_all_rules(tenant)
    # Loaded: answer now. The git fetch that comes due every SCHEMA_TTL_SECONDS
    # runs behind the request instead of inside it.
    now = time.time()
    with _schema_lock:
        due = now - _schema_checked_at.get(tenant, 0.0) >= SCHEMA_CHECK_SECONDS
        if due:
            _schema_checked_at[tenant] = now
    if due:
        threading.Thread(target=_load_schema, args=(mgr, tenant), name="ui_schema", daemon=True).start()
    return rules


def warm_up() -> None:
    """Compare every target once at startup, so the first page served is not the one that waits on every sink."""
    try:
        from app.schema_registry.manager import get_schema_manager
        tenants = get_schema_manager().list_tenant_ids() or [os.getenv("UI_DEFAULT_TENANT") or "default"]
        for tenant in tenants:
            views.compare_all(_rules(tenant), tenant, ledger.list_targets(tenant))
    except Exception:
        logger.warning("ui: warm-up failed", exc_info=True)


def _viewer(request: Request) -> access.Viewer:
    try:
        return access.viewer(request.cookies.get(sessions.SESSION_COOKIE))
    except access.Unauthenticated as exc:
        raise HTTPException(status_code=401, detail="sign in required") from exc
    except sessions.AuthConfigError as exc:
        # Misconfigured sign-in stays closed rather than falling back to an open UI.
        logger.error("ui auth: %s", exc)
        raise HTTPException(status_code=503, detail="sign-in is misconfigured; the orchestrator's log says why") from exc


class _Refused(HTTPException):
    """The rule exists and was refused when it was loaded (it names no environments): it answers 409 with the reason
    to whoever may see it, and the rule's own page shows it as refused."""

    def __init__(self, rule: dict, tenant: str, why: str) -> None:
        super().__init__(status_code=409, detail=why)
        self.rule, self.tenant = rule, tenant


def _find_rule(tenant: str, platform: str, datasource: str) -> dict:
    for rule in _rules(tenant):
        if rule.get("platform") == platform and rule_name(rule) == datasource:
            return rule
    raise HTTPException(status_code=404, detail=f"no rule {platform}/{datasource} for tenant {tenant!r}")


def _visible_rule(viewer: access.Viewer, tenant: str, platform: str, datasource: str,
                  records: list[dict]) -> tuple[dict, access.Access]:
    try:
        rule = _find_rule(tenant, platform, datasource)
    except HTTPException:
        # A refused rule is not loaded, but whoever may read it is told why, not that it does not exist.
        from app.pipeline import rule_layers
        for refused, why in rule_layers.refused_rules(tenant):
            if refused.get("platform") == platform and rule_name(refused) == datasource:
                if viewer.rule_access(refused, [], tenant).read:
                    raise _Refused(refused, tenant, why)
        raise
    perm = viewer.rule_access(rule, records, tenant)
    if not perm.read:
        raise HTTPException(status_code=404, detail=f"no rule {platform}/{datasource} for tenant {tenant!r}")
    return rule, perm


def _visible(viewer: access.Viewer, tenant: str) -> tuple[list[tuple[dict, access.Access]], list[dict]]:
    """The rules the viewer can see (with what they may do) and the environments they can see."""
    records = snapshot.list_targets(tenant)
    visible = viewer.visible_rules(_rules(tenant), records, tenant)
    by_datasource = {rule_name(rule): rule for rule, _ in visible}
    shown = [rec for rec in records if rec.get("datasource") in by_datasource
             and viewer.can_see_target(by_datasource[rec["datasource"]], rec)]
    return visible, shown


def _visible_names(viewer: access.Viewer, tenant: str) -> set[str] | None:
    """Names of the rules the viewer can see; None when everything is visible."""
    if not viewer.authenticated:
        return None
    from app.pipeline import rule_layers

    names = {views.rule_name(rule) for rule, _ in viewer.visible_rules(_rules(tenant), snapshot.list_targets(tenant), tenant)}
    # A refused rule is not loaded, but whoever may read it sees its events (the one that says it was refused).
    refused = [rule for rule, _ in rule_layers.refused_rules(tenant)]
    return names | {views.rule_name(rule) for rule, _ in viewer.visible_rules(refused, [], tenant)} if refused else names


def _visible_everywhere(viewer: access.Viewer, tenants: list[str]) -> list[tuple[str, list[tuple[dict, access.Access]], list[dict]]]:
    """Per tenant: the rules the viewer can see (with what they may do) and the
    environments they can see. A tenant with no rule the viewer can see is left
    out, so it does not appear anywhere in what they are shown."""
    def one(tenant: str):
        visible, records = _visible(viewer, tenant)
        return tenant, visible, records

    if len(tenants) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(tenants)), thread_name_prefix="ui_tenant") as pool:
            found = list(pool.map(one, tenants))
    else:
        found = [one(t) for t in tenants]
    return [f for f in found if f[1]]


def _resolve_rule(request: Request, viewer: access.Viewer, platform: str, datasource: str, tenant: str | None,
                  ) -> tuple[str, dict, access.Access, list[dict]]:
    """The visible rule for platform/datasource: in the tenant asked for, else in
    the only visible tenant that has it — (tenant, rule, permission, the tenant's
    environments). 404 when none does (a rule the viewer cannot see answers like
    one that does not exist); 409 when several do, naming the tenants."""
    found = []
    for t in _tenants(request, tenant):
        records = snapshot.list_targets(t)
        try:
            rule, perm = _visible_rule(viewer, t, platform, datasource, records)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            continue
        found.append((t, rule, perm, records))
    if not found:
        raise HTTPException(status_code=404, detail=f"no rule {platform}/{datasource}")
    if len(found) > 1:
        names = ", ".join(t for t, *_ in found)
        raise HTTPException(status_code=409, detail=f"rule {platform}/{datasource} exists in tenants {names}: say which with ?tenant=")
    return found[0]


def _rules_per_platform(tenants: list[str]) -> dict[str, int]:
    """How many rules of *tenants* each platform holds — for "connect GitHub to see 3 more"."""
    counts: dict[str, int] = {}
    for tenant in tenants:
        for rule in _rules(tenant):
            platform = rule.get("platform", "")
            counts[platform] = counts.get(platform, 0) + 1
    return counts


def _hidden(viewer: access.Viewer, tenants: list[str]) -> list[dict]:
    """Rules the viewer cannot see for want of a connection: those on a platform
    that sign-in covers and this session has not connected, counted per platform.
    Only counts, no names or tenants (what /auth/session already says). Rules on
    a connected platform the viewer cannot read are not counted: that would show
    that a private repository's rules exist."""
    if not viewer.authenticated or viewer.is_admin:
        return []
    cfg = sessions.config()
    if cfg is None:
        return []
    connected = set(getattr(viewer, "identities", {}))
    return [{"platform": p, "rules": n} for p, n in sorted(_rules_per_platform(tenants).items())
            if p in cfg.platforms and p not in connected]


def _stale(tenants: list[str]) -> dict[str, str]:
    """{"stale": since} when what this page shows of a tenant's ledger was not checked against Redis since then (Redis
    does not answer, app/ui/snapshot.py), else nothing. The page says so; the data is the last it read."""
    since = [found for t in tenants if (found := snapshot.stale_since(t))]
    return {"stale": min(since)} if since else {}


@router.get("/rules")
def list_rules(request: Request, tenant: str | None = Query(None),
               viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    tenants = _tenants(request, tenant)
    rules: list[dict] = []
    for t, visible, records in _visible_everywhere(viewer, tenants):
        tasks = snapshot.list_tasks(t, limit=200)
        views.compare_all([rule for rule, _ in visible], t, records)
        rules += [{**views.rule_view(rule, t, records, tasks), "canSync": perm.can_sync} for rule, perm in visible]
    rules += _refused_views(viewer, tenants)
    hidden = _hidden(viewer, tenants)
    return {"rules": rules, **({"hidden": hidden} if hidden else {}), **_stale(tenants)}


def _refused_views(viewer: access.Viewer, tenants: list[str]) -> list[dict[str, Any]]:
    """The rules refused when they were loaded (they name no environments) that the viewer may read, with why: listed so
    they do not simply vanish. (Each tenant's rules were loaded just before, which is what records the refusals.)"""
    from app.pipeline import rule_layers

    out: list[dict[str, Any]] = []
    for t in tenants:
        refused = rule_layers.refused_rules(t)
        if not refused:
            continue
        seen = {views.rule_name(rule): why for rule, why in refused}
        for rule, _ in viewer.visible_rules([rule for rule, _ in refused], [], t):
            out.append(views.refused_view(rule, t, seen[views.rule_name(rule)]))
    return out


@router.get("/rules/{platform}/{datasource}")
def get_rule(request: Request, platform: str, datasource: str, tenant: str | None = Query(None),
             fresh: bool = Query(False, description="read the sinks now instead of answering from the last read"),
             viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    try:
        tenant, rule, perm, records = _resolve_rule(request, viewer, platform, datasource, tenant)
    except _Refused as refused:
        return views.refused_view(refused.rule, refused.tenant, str(refused.detail))
    records = [r for r in records if r.get("datasource") == datasource and viewer.can_see_target(rule, r)]
    if fresh:
        # A person pressed Refresh: they changed something and want to see it, not the last answer. Each environment
        # is read now, together (one slow sink costs its own wait, not the sum), and the view below is built from those.
        from concurrent.futures import ThreadPoolExecutor
        from app.pipeline import repo_scope
        fed = [r for r in records if repo_scope.branch_for(rule, r["env"])]
        if fed:
            with ThreadPoolExecutor(max_workers=min(8, len(fed)), thread_name_prefix="ui_fresh") as pool:
                list(pool.map(lambda rec: views.compare(rule, tenant, rec, fresh=True), fed))
    view = views.rule_view(rule, tenant, records, snapshot.list_tasks(tenant, limit=200))
    _say_what_feeds(viewer, rule, tenant, view.get("targets") or [])
    return {**view, "canSync": perm.can_sync, **_stale([tenant])}


def _say_what_feeds(viewer: access.Viewer, rule: dict, tenant: str, targets: list[dict]) -> None:
    """Mark each environment with the branch that feeds it (`fedBy`), or why none does (`notFed`).

    The ledger keeps every environment a rule ever wrote. After the rule changes (branch_as_env turned off, a
    branch_map entry removed) some are fed by nothing any more; the UI shows them, with their keys and history, but
    cannot offer to sync them. The answer is the permission engine's own, so what the UI shows is what a sync would do."""
    try:
        decisions = viewer.decide_many(rule, "dry_run", [target.get("env", "") for target in targets], tenant)
    except HTTPException:
        return              # permissions are unavailable: the rule view still shows, without the marks
    for target in targets:
        decision = decisions[target.get("env", "")]
        if decision.branch:
            target["fedBy"] = decision.branch
        elif decision.denied_by == "rule":
            target["notFed"] = decision.reason.removeprefix("permission denied: ")


# Before the routes that end in a fixed word: a view called `keys` or `history` is still a definition.
@router.get("/rules/{platform}/{name}/targets/{env:path}/definitions/{definition}")
def definition_change(request: Request, platform: str, name: str, env: str, definition: str,
                      tenant: str | None = Query(None), viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    """A view or function varTrack made in the database of *env*: Git's text, the database's own text right after it was
    made, and its text now, so that a change made by hand shows as the lines it changed. Only a definition varTrack
    recorded is answered; any other name is 404, so the route reads nothing else. Reads, changes nothing."""
    from app.pipeline import schema_rules
    from app.pipeline.sinks import create_sink

    tenant, rule, _, records = _resolve_rule(request, viewer, platform, name, tenant)
    record = next((r for r in records if r.get("datasource") == rule_name(rule) and r.get("env") == env), None)
    if record is None or not viewer.can_see_target(rule, record):
        raise HTTPException(status_code=404, detail=f"{env} has not been synced yet")
    if not schema_rules.is_schema_rule(rule):
        raise HTTPException(status_code=404, detail=f"{platform}/{name} has no definitions")
    try:
        sink = create_sink(datasource=rule.get("datasource", ""), rule_config=rule, tenant_id=tenant)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=errors.sentence(
            exc, doing=f"connect to {views.sink_type(rule)}", store=views.sink_type(rule))) from exc
    try:
        found = sink.definition_change(env, definition)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=errors.sentence(
            exc, doing=f"read {definition} in {env} from {views.sink_type(rule)}",
            store=views.sink_type(rule))) from exc
    finally:
        try:
            sink.close()
        except Exception:
            pass
    if found is None:
        raise HTTPException(status_code=404, detail=f"varTrack made no definition named {definition} in {env}")
    return found


# {env:path}: an environment can be a branch name with a slash (branch_as_env: feature/login), and the proxy hands the
# route the decoded path, so a plain {env} would never match it.
@router.get("/rules/{platform}/{datasource}/targets/{env:path}/keys")
def list_keys(request: Request, platform: str, datasource: str, env: str, tenant: str | None = Query(None),
              viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    from app.pipeline import repo_scope

    tenant, rule, _, _ = _resolve_rule(request, viewer, platform, datasource, tenant)
    record = snapshot.get_target(tenant, datasource, env)
    if record is None or not viewer.can_see_target(rule, record):
        raise HTTPException(status_code=404, detail=f"{env} has not been synced yet")
    if not repo_scope.branch_for(rule, env):
        # A leftover: nothing in Git feeds it, so there is nothing to compare what varTrack once wrote with.
        raise HTTPException(status_code=409, detail=repo_scope.nothing_feeds(rule, env))
    try:
        return {"keys": views.key_entries(rule, tenant, record)}
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _contents_of(rule: dict, tenant: str, env: str) -> dict[str, str]:
    """What the database of *env* holds, read now; 409 for a rule whose sink keeps nothing to compare, 502 when it
    cannot be read."""
    from app.pipeline.sinks import create_sink

    try:
        sink = create_sink(datasource=rule.get("datasource", ""), rule_config=rule, tenant_id=tenant)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=errors.sentence(
            exc, doing=f"connect to {views.sink_type(rule)}", store=views.sink_type(rule))) from exc
    try:
        found = sink.contents(env)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=errors.sentence(
            exc, doing=f"read {env} from {views.sink_type(rule)}", store=views.sink_type(rule))) from exc
    finally:
        try:
            sink.close()
        except Exception:
            pass
    if found is None:
        raise HTTPException(status_code=409, detail=f"{views.sink_type(rule)} keeps no objects to compare: only a "
                                                    "database rule can be compared with another environment")
    return found


@router.get("/rules/{platform}/{datasource}/targets/{env:path}/compare")
def compare_environments(request: Request, platform: str, datasource: str, env: str,
                         with_target: str = Query(..., description="the environment to compare it with"),
                         with_rule: str | None = Query(None, alias="with", description="platform/datasource of the "
                                                       "rule the other environment belongs to, when it is another"),
                         tenant: str | None = Query(None), viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    """The objects (migrations, tables, columns, indexes, views, collections) one environment's database holds that
    the other's does not, or holds differently. Reads both databases, changes nothing."""
    tenant, rule, _, records = _resolve_rule(request, viewer, platform, datasource, tenant)
    other_rule, other_records = rule, records
    if with_rule:
        other_platform, _, other_datasource = with_rule.partition("/")
        if not other_datasource:
            raise HTTPException(status_code=400, detail="with is platform/datasource")
        _, other_rule, _, other_records = _resolve_rule(request, viewer, other_platform, other_datasource, tenant)

    def seen(rule_: dict, all_: list[dict], name: str) -> None:
        record = next((r for r in all_ if r.get("datasource") == rule_name(rule_) and r.get("env") == name), None)
        if record is None or not viewer.can_see_target(rule_, record):
            raise HTTPException(status_code=404, detail=f"{name} has not been synced yet")

    seen(rule, records, env)
    seen(other_rule, other_records, with_target)
    mine, theirs = _contents_of(rule, tenant, env), _contents_of(other_rule, tenant, with_target)
    return compare_report.report(env, mine, with_target, theirs)


@router.get("/rules/{platform}/{name}/targets/{env:path}/history")
def database_history(request: Request, platform: str, name: str, env: str, limit: int = Query(200, ge=1, le=1000),
                     tenant: str | None = Query(None), viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    """What the database of *env* says it has done: the rows of its history table, newest first, each with how it came to
    be (ran, found, adopted, made). `supported` is false for a rule that keeps no such table. Reads, changes nothing."""
    from app.pipeline import schema_rules
    from app.pipeline.sinks import create_sink

    tenant, rule, _, records = _resolve_rule(request, viewer, platform, name, tenant)
    record = next((r for r in records if r.get("datasource") == rule_name(rule) and r.get("env") == env), None)
    if record is None or not viewer.can_see_target(rule, record):
        raise HTTPException(status_code=404, detail=f"{env} has not been synced yet")
    if not schema_rules.is_schema_rule(rule):
        return {"supported": False, "rows": [], "total": 0, "shape": None, "error": None}
    failure = None
    found: dict[str, Any] | None = None
    try:
        sink = create_sink(datasource=rule.get("datasource", ""), rule_config=rule, tenant_id=tenant)
        try:
            found = sink.history(env, limit)
        finally:
            try:
                sink.close()
            except Exception:
                pass
    except Exception as exc:
        failure = errors.sentence(
            exc, doing=f"read the history of {env} from {views.sink_type(rule)}", store=views.sink_type(rule))
    if found is None and failure is None:
        return {"supported": False, "rows": [], "total": 0, "shape": None, "error": None}
    return {"supported": True, "rows": [], "total": 0, "shape": None, **(found or {}), "error": failure}


def _git_url(record: dict | None, rule: dict) -> str:
    """The repository a sync reads: the one the environment was last synced from, else the rule's own. An environment the CLI
    wrote last (`vt sync --file`: its "repository" is `local`, there is no Git behind it) is read from the rule's repository
    like any other: the next sync puts Git's file back."""
    recorded = (record or {}).get("repoUrl") or ""
    return recorded if "://" in recorded or recorded.startswith("git@") else rule.get("repo_url", "")


@router.post("/rules/{platform}/{datasource}/sync")
def sync_rule(request: Request, platform: str, datasource: str, body: SyncRequest, tenant: str | None = Query(None),
              viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    """Re-read the rule's file from Git at the branch head and write it to each environment."""
    from app.pipeline.git_extractor import GitExtractor
    from app.tasks.etl import process_webhook_task

    tenant, rule, _, records = _resolve_rule(request, viewer, platform, datasource, tenant)
    mine = [r for r in records if r.get("datasource") == datasource]
    hidden = {r["env"] for r in mine if not viewer.can_see_target(rule, r)}
    envs = body.envs or [r["env"] for r in mine if r["env"] not in hidden]
    for env in envs:
        if env in hidden:
            raise HTTPException(status_code=404, detail=f"{env} has not been synced yet")
    if not envs:
        raise HTTPException(status_code=400, detail="no environments to sync — push to Git first")
    # The permission engine says whether each environment may be synced (a dry run
    # writes nothing and needs read access only), and which branch it judged: the one
    # read below, so what was permitted is what is synced.
    dry_run = body.dryRun or body.preview
    action = "dry_run" if dry_run else "sync"
    decisions = {env: viewer.decide(rule, action, env, tenant) for env in envs}
    for env, decision in decisions.items():
        if not decision.allowed:
            raise HTTPException(status_code=403, detail=decision.reason or f"{action} of {env} is not permitted")

    rule_config = dict(rule)
    if body.prune:
        rule_config["prune"] = True

    extractor = GitExtractor()
    task_ids: list[str] = []
    for env in envs:
        record = ledger.get_target(tenant, datasource, env)
        branch = decisions[env].branch
        if not branch:
            # The engine refuses an environment nothing feeds (403, with the reason), so this is its bug, not the
            # caller's: say so rather than guess a branch.
            raise HTTPException(status_code=500, detail=f"the permission engine allowed {env} but named no branch "
                                                        f"to read; nothing was synced")
        repo_url = _git_url(record, rule)
        try:
            from app.pipeline.git_credentials import credential_for
            # fresh: the sync is what the person pressed after their push, so it reads the branch as it is now
            sha = extractor.get_commit_sha(repo_url, branch, token=credential_for(rule, repo_url), fresh=True)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=errors.sentence(
                exc, doing=f"read {branch} from Git", store="the Git server")) from exc
        task = process_webhook_task.apply_async(
            kwargs={
                "platform": platform,
                "datasource": datasource,
                "raw_payload": json.dumps({
                    "ref": f"refs/heads/{branch}",
                    "after": sha,
                    "repository": {"full_name": repo_url},
                    "commits": [],
                }),
                "headers": {ledger.TRIGGER_HEADER: "ui", **({ledger.PREVIEW_HEADER: "1"} if body.preview else {})},
                "received_at": time.time(),
                "queued_at": time.time(),
                "rule_config": rule_config,
                "tenant_id": tenant,
                "dry_run": dry_run,
                # Sent only when asked for: a worker of the version before does not know it.
                **({"write_all": True} if body.writeAll and not dry_run else {}),
            },
            queue="sync",
        )
        # Accepted: show it now, before a worker has it.
        recorder.task_queued(
            task.id, tenant=tenant, platform=platform, datasource=datasource, trigger="ui", repo_url=repo_url,
            ref=branch, revision=sha, dry_run=dry_run, env=env, preview=body.preview,
        )
        task_ids.append(task.id)
    return {"taskIds": task_ids}


@router.delete("/rules/{platform}/{datasource}/targets/{env:path}", status_code=204)
def forget_target(request: Request, platform: str, datasource: str, env: str, tenant: str | None = Query(None),
                  viewer: access.Viewer = Depends(_viewer)) -> Response:
    """Forget an environment no branch feeds any more. Only an administrator may (with sign-in on), and only an
    environment the rule no longer writes: one it does write would simply be recorded again by the next sync."""
    from app.pipeline import repo_scope, write_order
    from app.pipeline.stage_sync import place_of

    tenant, rule, _, _ = _resolve_rule(request, viewer, platform, datasource, tenant)
    if viewer.authenticated and not viewer.is_admin:
        raise HTTPException(status_code=403, detail="only a varTrack administrator can forget an environment")
    if repo_scope.branch_for(rule, env):
        raise HTTPException(status_code=409, detail=f"{env} is still fed by a branch of the rule: it is not forgotten, "
                                                    f"and the next sync records it again")
    try:
        held = ledger.entries_of(ledger.get_target(tenant, datasource, env))
    except Exception:
        held = {}           # forget_target says what is wrong
    if not ledger.forget_target(tenant, datasource, env):
        raise HTTPException(status_code=404, detail=f"{env} is not recorded for this rule")
    # What was applied there is forgotten with it, so a push of the same commit writes and records it again.
    place = place_of(datasource, rule, tenant, env)
    for name, entry in held.items():
        write_order.forget_applied(datasource=datasource, place=place, file_path=ledger.entry_file(name, entry))
    return Response(status_code=204)


@router.get("/events")
def list_events(request: Request, rule: str | None = None, limit: int = Query(200, ge=1, le=1000),
                tenant: str | None = Query(None), viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    events: list[dict] = []
    for t in _tenants(request, tenant):
        found = snapshot.list_events(t, rule=rule, rules=_visible_names(viewer, t), limit=limit)
        events += [{**e, "tenant": t} for e in found]
    events.sort(key=lambda e: e.get("time") or "", reverse=True)
    return {"events": events[:limit], **_stale(_tenants(request, tenant))}


@router.get("/tasks")
def list_tasks(request: Request, rule: str | None = None, limit: int = Query(100, ge=1, le=500),
               tenant: str | None = Query(None), viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    tasks: list[dict] = []
    for t in _tenants(request, tenant):
        found = snapshot.list_tasks(t, rule=rule, rules=_visible_names(viewer, t), limit=limit)
        tasks += [{**views.public_task(task), "tenant": t} for task in found]
    tasks.sort(key=lambda task: task.get("createdAt") or "", reverse=True)
    return {"tasks": tasks[:limit], **_stale(_tenants(request, tenant))}


@router.get("/tasks/{task_id}")
def get_task(task_id: str, viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    task = ledger.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="no such task")
    if viewer.authenticated:
        names = _visible_names(viewer, task.get("tenant") or "default")
        if task.get("rule") not in (names or set()):
            raise HTTPException(status_code=404, detail="no such task")
    return {**views.public_task(task), "tenant": task.get("tenant") or "default"}


# ── Bundle ────────────────────────────────────────────────────────────────────

_bundle_cache: tuple[float, dict] | None = None


def _cue_bundle() -> dict:
    global _bundle_cache
    if _bundle_cache and time.time() - _bundle_cache[0] < 60:
        return _bundle_cache[1]
    from app.config import load_bundle, settings
    bundle = load_bundle(settings.CONFIG_PATH, _bundle_cache[1] if _bundle_cache else None) if settings.CONFIG_PATH else {}
    _bundle_cache = (time.time(), bundle or {})
    return _bundle_cache[1]


_SECRET_WORDS = ("password", "secret", "token", "key", "credential")
_URL_USERINFO = re.compile(r"(?P<scheme>[a-z][a-z0-9+.\-]*://)[^/@\s]+@", re.IGNORECASE)


def _redact(value: str) -> str:
    """'mongodb://admin:pw@mongo:27017' → 'mongodb://***@mongo:27017'."""
    return _URL_USERINFO.sub(r"\g<scheme>***@", value)


def _public_detail(cfg: dict) -> dict[str, str]:
    """Connection settings worth showing; anything credential-like is left out or masked."""
    out: dict[str, str] = {}
    for k, v in cfg.items():
        if any(w in k.lower() for w in _SECRET_WORDS) or isinstance(v, (dict, list)) and k != "hosts":
            continue
        out[k] = _redact(", ".join(map(str, v)) if isinstance(v, list) else str(v))
    return out


def _endpoint(cfg: dict) -> str:
    for k in ("endpoint", "api_server"):
        if cfg.get(k):
            url = str(cfg[k])
            return url.split("@", 1)[1] if "@" in url else url
    if cfg.get("hosts"):
        return ", ".join(cfg["hosts"])
    if cfg.get("host"):
        return f"{cfg['host']}:{cfg.get('port', '')}".rstrip(":")
    if cfg.get("bucket"):
        return f"s3://{cfg['bucket']}"
    return cfg.get("namespace", "") or ""


@router.get("/bundle")
def get_bundle(request: Request, tenant: str | None = Query(None),
               viewer: access.Viewer = Depends(_viewer)) -> dict[str, Any]:
    bundle = _cue_bundle()
    seen_in = _visible_everywhere(viewer, _tenants(request, tenant))
    # (tenant, rule) of every rule the viewer can see.
    rules = [(t, rule) for t, visible, _ in seen_in for rule, _ in visible]

    platforms = []
    for wrapper in bundle.get("platforms", []):
        for kind, cfg in wrapper.items():
            name = f"{kind}-{cfg['tag']}" if cfg.get("tag") else kind
            platforms.append({
                "name": name,
                "endpoint": cfg.get("endpoint", ""),
                "pushEvent": cfg.get("push_event_name", "push"),
                "prEvent": cfg.get("pr_event_name", "pull_request"),
            })

    used_by: dict[str, list[dict[str, str]]] = {}
    for t, rule in rules:
        used_by.setdefault(rule.get("datasource", ""), []).append({"tenant": t, "name": views.rule_name(rule)})

    datasources = []
    seen: set[str] = set()
    for wrapper in bundle.get("datasources", []):
        for kind, cfg in wrapper.items():
            name = f"{kind}-{cfg['tag']}" if cfg.get("tag") else kind
            seen.add(name)
            if viewer.authenticated and name not in used_by:
                continue  # only the sinks behind rules this user can see
            datasources.append({
                "name": name, "type": kind, "endpoint": _endpoint(cfg),
                "detail": _public_detail(cfg), "rules": used_by.get(name, []),
            })
    # A rule's datasource config.cue does not declare: its sink runs on its defaults (a rule's own
    # copy of a connection setting is never read), so there is no connection to show.
    for _, rule in rules:
        name = rule.get("datasource", "")
        if name in seen:
            continue
        seen.add(name)
        datasources.append({
            "name": name, "type": views.sink_type(rule), "endpoint": "",
            "detail": {"declared": "not in config.cue: the sink uses its defaults"},
            "rules": used_by.get(name, []),
        })

    secret_managers = []
    for wrapper in bundle.get("secret_managers", []) or bundle.get("secretManagers", []) or []:
        for kind, cfg in wrapper.items():
            secret_managers.append({"name": cfg.get("tag") or kind, "type": kind, "endpoint": cfg.get("endpoint", "")})

    visible = {t for t, _ in rules}
    # Each tenant's schema repository is declared on the tenant (config.cue's `tenants`): show those of the tenants the viewer sees.
    schema_repos = [
        {"tenant": str(t.get("name")), "platform": str(repo.get("platform", "")), "repo": str(repo["repo"]), "branch": str(repo.get("branch") or "main")}
        for t in bundle.get("tenants") or []
        if t.get("name") in visible and (repo := t.get("schema_repo") or {}).get("repo")
    ]
    return {
        "tenants": sorted(visible),
        "platforms": platforms,
        "datasources": datasources,
        "secretManagers": secret_managers,
        "schemaRepos": schema_repos,
    }
