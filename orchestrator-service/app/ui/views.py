"""
app/ui/views.py
────────────────
Builds the JSON the web UI reads: rules from the tenant's bundle, one target
per environment that has been synced, and — for each target — the current
state read back from the sink compared with the desired state from Git.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app import errors
from app.pipeline import repo_scope
from app.pipeline.sinks.base import strategy_of
from app.pipeline.rule_layers import rule_name as _rule_identity
from app.tasks.payload import extract_prune_config
from app.ui import ledger

logger = logging.getLogger(__name__)

SINK_TYPES = ("mongo", "redis", "zookeeper", "s3", "configmap", "helm", "linux_server", "git", "sql", "oci")

# A comparison is answered from the cache for this long; after that the cached
# one is still answered at once while the sink is read again in the background
# (stale-while-revalidate), so a page never waits on a sink it has read before.
COMPARE_TTL_SECONDS = float(os.getenv("UI_COMPARE_TTL_SECONDS", "10"))
# (tenant, datasource, env) → (read started at, desired-state task id, result)
_compare_cache: dict[tuple, tuple[float, str | None, dict]] = {}
_compare_reading: dict[tuple, threading.Event] = {}  # reads in progress, by cache key
_compare_lock = threading.Lock()
_refresh_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ui_refresh")


def sink_type(rule: dict) -> str:
    """The sink kind the rule's datasource name says ("mongo-primary" is a mongo)."""
    from app.pipeline.sinks.settings import kind_of
    return kind_of(str(rule.get("datasource", ""))) or "mongo"


def rule_name(rule: dict) -> str:
    return f"{rule.get('platform', 'github')}/{_rule_identity(rule)}"


def _sync_mode(raw: Any) -> str:
    """The rule's mode by its short name; unset is AUTO. A refused rule is listed too, and its mode may be the reason:
    that one is shown as written."""
    from app.utils.enums.sync_mode import SyncMode, parse_sync_mode

    try:
        mode = parse_sync_mode(raw)
    except ValueError:
        return str(raw)
    return SyncMode.AUTO.name if mode == SyncMode.UNSPECIFIED else mode.name


def _apply_commit(raw: Any) -> str:
    """The rule's apply_commit by its short name; unset is NEWEST. A refused rule's is shown as written."""
    from app.utils.enums.apply_commit import ApplyCommit, apply_commit_problem, applies_newest

    if apply_commit_problem(raw):
        return str(raw)
    return (ApplyCommit.NEWEST if applies_newest({"apply_commit": raw}) else ApplyCommit.PUSHED).name


def _prune(rule: dict) -> dict:
    p = extract_prune_config(rule)
    return {"enabled": p.enabled, "protection": p.protection}


def _settings(rule: dict):
    from app.pipeline.sinks.settings import for_rule
    try:
        return for_rule(rule)
    except ValueError:
        return None


def destination(rule: dict, tenant: str, env: str) -> str:
    """Where this rule writes for *env*, as the sink resolves it: the datasource's settings in
    config.cue and the rule's destination_template (app/pipeline/destinations.py, the one answer)."""
    from app.pipeline.destinations import destination_of

    settings = _settings(rule)
    if settings is None:
        return str(rule.get("datasource", ""))
    try:
        where = destination_of(settings.name, rule, tenant, env, settings)
    except (KeyError, IndexError, ValueError):
        return str(rule.get("destination_template") or rule.get("datasource", ""))
    if settings.kind == "mongo":
        return f"{settings.get('database', 'vartrack')}.{where}"
    if settings.kind == "s3":
        return f"s3://{where}/"
    return where or str(rule.get("datasource", ""))


# Stand-ins every sink keeps as they are when it makes a name safe (lowercase letters and digits).
_TENANT, _ENV = "vt0tenant0vt", "vt0env0vt"


def destination_template(rule: dict) -> str:
    """Where the rule writes, with {tenant} and {env} left in."""
    if rule.get("destination_template"):
        return rule["destination_template"]
    return destination(rule, _TENANT, _ENV).replace(_TENANT, "{tenant}").replace(_ENV, "{env}")


# Rule options (rule.proto) whose key in rule_base's output is not their name
# in camelCase.
UI_NAMES: dict[str, str] = {"suspend": "suspended"}

# Rule options the rule view does not show, and why. Every option of rule.proto
# is in rule_base's output or here, so a new option has to decide whether the
# page shows it (tests/unit/test_rule_options.py).
NOT_SHOWN_IN_UI: dict[str, str] = {
    "root_key": "an ETL detail; the rule page does not list it",
    "variables_map": "an ETL detail; the rule page does not list it",
    "overrides": "repository filtering; the page lists the repositories the rule ends up with",
    "adopt": "a takeover of a live database that is done once; the refusal and the dry run say what it waits for",
    "after": "which environment a database environment waits for; the environment shows that it is waiting",
    "force": "pins applied last; the page shows the rule as built, with them applied",
    "tenants": "which tenants may layer the rule; the page is already for one tenant",
    "drift_ignore": "its effect shows as the 'ignored' state of a key, not as a list of patterns",
    "strict_validation": "an ETL detail; a rejected file shows on its task",
    "schema_map": "an ETL detail; each file of a task shows which schema checked it",
    "schema_from_file": "an ETL detail; each file of a task shows which schema checked it",
    "schema_shape": "an ETL detail; a rejected file shows on its task",
    "branch": "which branch the periodic heal compares; the page lists the branches of the branch map",
    "repo_url": "where the rule's files are cloned from; the page lists the repositories",
    "key_format": "a sink's layout choice; the page shows the keys as written",
    "file_format": "a sink's layout choice; the page shows the keys as written",
    "xml_root_tag": "a sink's layout choice; the page shows the keys as written",
    "env_as_filename": "a sink's layout choice; the page shows the keys as written",
    "helm_values_mode": "a sink's layout choice; the page shows the keys as written",
    "s3_object_tags": "a sink's layout choice; the page shows the keys as written",
    "s3_tag_keys": "a sink's layout choice; the page shows the keys as written",
}


def _how_it_stores(rule: dict) -> dict[str, str]:
    """What the rule says of how it stores its values ("" when it does not say): two rules on one datasource
    differ here."""
    try:
        strategy = strategy_of(rule)
    except ValueError:
        strategy = "STRATEGY_UNSPECIFIED"
    structure = str(rule.get("data_structure") or "").upper().removeprefix("DATA_STRUCTURE_")
    return {"updateStrategy": "" if strategy == "STRATEGY_UNSPECIFIED" else strategy, "dataStructure": structure}


def rule_base(rule: dict, tenant: str) -> dict[str, Any]:
    repos = list(rule.get("repositories") or [])
    if not repos and rule.get("repo_url"):
        repos = [ledger.repo_name(rule["repo_url"])]
    file_path_map = rule.get("file_path_map") or {}
    return {
        "name": rule_name(rule),
        "tenant": tenant,
        "platform": rule.get("platform", "github"),
        "datasource": rule.get("datasource", ""),
        "sinkType": sink_type(rule),
        "repositories": repos,
        "excludeRepositories": list(rule.get("exclude_repositories") or []),
        **({"fileName": rule["file_name"]} if rule.get("file_name") else {}),
        # bundle.json maps env → path; the UI shows path → env.
        "filePathMap": {path: env for env, path in file_path_map.items()} if file_path_map else {},
        "branchMap": dict(rule.get("branch_map") or {}),
        "branchAsEnv": bool(rule.get("branch_as_env", False)),
        "prAsEnv": bool(rule.get("pr_as_env", False)),
        "tagAsEnv": bool(rule.get("tag_as_env", False)),
        "destinationTemplate": destination_template(rule),
        **_how_it_stores(rule),
        "syncMode": _sync_mode(rule.get("sync_mode")),
        "applyCommit": _apply_commit(rule.get("apply_commit")),
        "selfHeal": bool(rule.get("self_heal", False)),
        "suspended": bool(rule.get("suspend", False)),
        "prune": _prune(rule),
        **({"secretManager": rule["secret_manager"]} if rule.get("secret_manager") else {}),
    }


# ── Current vs desired ────────────────────────────────────────────────────────

def _read_current(rule: dict, tenant: str, env: str, keys: list[str]) -> tuple[dict[str, str] | None, str | None]:
    """Current values of *keys* in the sink, or (None, reason) when they can't be read."""
    from app.pipeline.sinks import create_sink
    from app.pipeline.sinks.base import BaseSink

    datasource = rule.get("datasource", "")
    try:
        sink = create_sink(datasource=datasource, rule_config=rule, tenant_id=tenant)
    except Exception as exc:
        return None, errors.public(exc, doing=f"connect to {sink_type(rule)}", store=sink_type(rule))
    try:
        if type(sink).read_values is BaseSink.read_values:
            return None, f"reading current values from {sink_type(rule)} isn't supported yet"
        sink.strict_reads = True  # a failed read is "can't tell", not "every key is missing"
        return sink.read_values(keys, _rule_identity(rule), env), None
    except Exception as exc:
        return None, errors.public(exc, doing=f"read {env} from {sink_type(rule)}", store=sink_type(rule))
    finally:
        try:
            sink.close()
        except Exception:
            pass


def _unmanaged(rule: dict, tenant: str, env: str, keys: Collection[str] = (),
               definitions: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """What the sink found that no key of Git speaks of, to show and not count (BaseSink.unmanaged). *definitions*, when
    given, is filled with {name: kind} of the views and functions among them that were changed or dropped by hand."""
    from app.pipeline.sinks import create_sink, rule_sink_class
    from app.pipeline.sinks.base import BaseSink

    datasource = rule.get("datasource", "")
    cls = rule_sink_class(rule, datasource)
    if cls is None or cls.unmanaged is BaseSink.unmanaged:
        return []
    try:
        sink = create_sink(datasource=datasource, rule_config=rule, tenant_id=tenant)
        try:
            found = sink.unmanaged(env, keys)
            if definitions is not None:
                definitions.update(sink.changed_definitions)
            return found
        finally:
            sink.close()
    except Exception:
        logger.debug("unmanaged state of %s/%s not read", datasource, env, exc_info=True)
        return []


def _drift_note(rule: dict, tenant: str, env: str) -> str:
    """What the sink adds about a difference found in *env*, such as who made it (BaseSink.drift_note); "" for a
    sink that says nothing, or one that cannot be asked."""
    from app.pipeline.sinks import create_sink, rule_sink_class
    from app.pipeline.sinks.base import BaseSink

    datasource = rule.get("datasource", "")
    cls = rule_sink_class(rule, datasource)
    if cls is None or cls.drift_note is BaseSink.drift_note:
        return ""
    try:
        sink = create_sink(datasource=datasource, rule_config=rule, tenant_id=tenant)
        try:
            return sink.drift_note(env)
        finally:
            sink.close()
    except Exception:
        logger.debug("drift note of %s/%s not read", datasource, env, exc_info=True)
        return ""


WOULD_CHANGE_LIMIT = 200      # keys listed per kind: the counts say how many there are
_VALUE_LIMIT = 200            # characters of a value shown


def _shown(value: Any) -> str:
    text = str(value)
    return text if len(text) <= _VALUE_LIMIT else text[:_VALUE_LIMIT] + "…"


def schema_plan(rule: dict, tenant: str, env: str, data: Any, file_path: str) -> dict[str, Any]:
    """would_change for a database's structure: what a sync would create, change, run and drop. The same shape, so
    the report shows it: "added" lists the steps, "problems" why a sync would fail."""
    from app.pipeline.sinks import create_sink

    sink: Any = create_sink(datasource=rule.get("datasource", ""), rule_config=rule, tenant_id=tenant)
    try:
        planned = sink.plan(data, env, file_path)
    finally:
        sink.close()
    steps = planned["plan"] + [f"would fail: {p}" for p in planned["problems"]]
    return {
        "added": steps[:WOULD_CHANGE_LIMIT], "addedCount": len(steps),
        "changed": [], "changedCount": 0, "unchanged": planned["unchanged"], "secrets": 0,
        **planned,
    }


def would_change(rule: dict, tenant: str, env: str, desired: dict[str, str],
                 secret_keys: frozenset[str] | set[str] = frozenset()) -> dict[str, Any]:
    """What a sync of *desired* would do to *env*: the values to write against what the sink holds now, key by key
    (the drift view's own comparison, ledger.key_state). {"added": keys the sink lacks, "changed": [{key, from, to}],
    "unchanged": a count}, each list cut to WOULD_CHANGE_LIMIT with its full count beside it. A secret is not compared
    (a dry run holds it masked): it is counted under "secrets". {"error": why} when the sink cannot be read."""
    keys = sorted(desired)
    current, error = _read_current(rule, tenant, env, keys)
    if current is None:
        return {"error": error}
    added: list[str] = []
    changed: list[dict[str, str]] = []
    unchanged = unreadable = 0
    for key in keys:
        if key in secret_keys:
            continue
        live = current.get(key)
        state = ledger.key_state(str(desired[key]), live)
        if state == "unreadable":
            unreadable += 1
        elif state == "missing":
            added.append(key)
        elif state == "drifted":
            changed.append({"key": key, "from": _shown(live), "to": _shown(desired[key])})
        else:
            unchanged += 1
    return {
        "added": added[:WOULD_CHANGE_LIMIT], "addedCount": len(added),
        "changed": changed[:WOULD_CHANGE_LIMIT], "changedCount": len(changed),
        "unchanged": unchanged,
        "secrets": sum(1 for key in keys if key in secret_keys),
        **({"unreadable": unreadable} if unreadable else {}),
    }


def _cache_key(rule: dict, tenant: str, record: dict) -> tuple:
    return (tenant, _rule_identity(rule), record["env"])


def _usable(hit: tuple | None, record: dict) -> bool:
    # Only a comparison against the desired state this record holds: one made
    # before the last sync says nothing about what that sync wrote.
    return hit is not None and hit[1] == record.get("lastSync", {}).get("taskId")


def current_record(rule: dict, record: dict) -> dict:
    """The target as the rule reads it now: its desired state is the files the rule names for the environment
    (repo_scope.files_of), not every file it was ever synced from. A rule whose file_name changed, or that sends the
    environment to another file, reads right at once, with no sync and no Forget, as a comparison with the rule as it
    is now (not as it was when the file was written). *record* itself when the rule's files are not known or all
    of them are in it."""
    files = repo_scope.files_of(rule, record.get("env", ""))
    if files is None:
        return record
    entries = ledger.entries_of(record)
    kept = {name: entry for name, entry in entries.items() if files.intersection(ledger.entry_paths(name, entry))}
    if len(kept) == len(entries):
        return record
    desired, digests, names = ledger.merge_entries(kept)
    return {**record, "desiredByFile": kept, "desired": desired, "secretDigests": digests, "files": names}


def compare(rule: dict, tenant: str, record: dict, *, fresh: bool = False) -> dict[str, Any]:
    """
    Compare a target's desired state with the sink.

    Answered from the cache: as is within COMPARE_TTL_SECONDS, and after that
    still at once while a background read refreshes it. Only a target not read
    since its last sync waits for the sink. *fresh* always reads now.
    """
    record = current_record(rule, record)
    key = _cache_key(rule, tenant, record)
    if fresh:
        # The watcher's drift check: a read that began earlier may predate the write it asks about.
        return _compare_now(rule, tenant, record, key)
    while True:
        with _compare_lock:
            hit = _compare_cache.get(key)
            if not _usable(hit, record):
                hit = None
            if hit and time.time() - hit[0] < COMPARE_TTL_SECONDS:
                return hit[2]
            reading = _compare_reading.get(key)
            if reading is None:
                reading = _compare_reading[key] = threading.Event()
                break
            if hit:
                return hit[2]  # stale, and already being read again
        # Another request is reading this sink for a comparison we lack: share its answer.
        reading.wait()
    if hit:
        try:
            _refresh_pool.submit(_read_and_release, rule, tenant, record, key, reading)
        except RuntimeError:  # pool shut down at interpreter exit
            _release(key, reading)
        return hit[2]
    return _read_and_release(rule, tenant, record, key, reading)


def _read_and_release(rule: dict, tenant: str, record: dict, key: tuple, reading: threading.Event) -> dict[str, Any]:
    try:
        return _compare_now(rule, tenant, record, key)
    finally:
        _release(key, reading)


def _release(key: tuple, reading: threading.Event) -> None:
    with _compare_lock:
        _compare_reading.pop(key, None)
    reading.set()


def _compare_now(rule: dict, tenant: str, record: dict, cache_key: tuple) -> dict[str, Any]:
    now = time.time()
    env = record["env"]
    desired: dict[str, str] = record.get("desired", {})
    digests: dict[str, str] = record.get("secretDigests", {})

    # Keys a file the rule no longer reads left in the sink (ledger.let_go): read too, and shown as "not in Git".
    left_behind: dict[str, tuple[dict, str]] = {
        k: (v, held.get("file", "")) for held in (record.get("letGo") or {}).values()
        for k, v in (held.get("keys") or {}).items() if k not in desired}
    current, error = _read_current(rule, tenant, env, [*desired, *left_behind])
    keys: list[dict[str, Any]] = []
    changed = missing = 0
    if current is not None:
        protection = _prune(rule)["protection"]
        # Keys the application changes itself: shown, never counted as drift.
        # A sync still writes them.
        ignore = [str(p) for p in rule.get("drift_ignore") or []]
        for key in sorted(desired):
            secret = key in digests
            live = current.get(key)
            state = ledger.key_state(desired[key], live, digests.get(key))
            if state == "unreadable":
                live = None
            elif any(fnmatch.fnmatch(key, p) for p in ignore):
                state = "ignored"
            elif state == "missing":
                missing += 1
            elif state == "drifted":
                changed += 1
            keys.append({
                "key": key,
                "gitValue": desired[key],
                **({"liveValue": ledger.SECRET_MASK if secret else live} if live is not None else {}),
                "secret": secret,
                "protected": any(fnmatch.fnmatch(key, p) for p in protection),
                "state": state,
                "sourceFile": (record.get("files") or [""])[0],
            })
        # What a file the rule stopped reading left behind: in the sink, not in Git, and not drift (the environment
        # reads Synced against the files the rule names now). One no longer in the sink is noted no more.
        from app.pipeline.sinks.base import Unreadable

        gone: list[str] = []
        for key in sorted(left_behind):
            held, file = left_behind[key]
            live = current.get(key)
            if live is None:
                gone.append(key)
            elif not isinstance(live, Unreadable):
                secret = held.get("digest") is not None
                keys.append({
                    "key": key,
                    **({"liveValue": ledger.SECRET_MASK if secret else live}),
                    "secret": secret,
                    "protected": any(fnmatch.fnmatch(key, p) for p in protection),
                    "state": "unmanaged",
                    "sourceFile": file,
                    "reason": "no longer read by the rule",
                })
        if gone:
            ledger.settle_let_go(tenant=tenant, datasource=_rule_identity(rule), env=env, gone=gone)
        definitions: dict[str, str] = {}
        for name, reason in _unmanaged(rule, tenant, env, list(desired), definitions):
            # drift_ignore names these too: a table an application makes itself is shown, and not reported.
            keys.append({"key": name, "liveValue": reason, "secret": False, "protected": False,
                         "state": "ignored" if any(fnmatch.fnmatch(name, p) for p in ignore) else "unmanaged",
                         "sourceFile": "", "reason": reason,
                         # A definition: the web UI offers what changed in it (the definition route).
                         **({"detail": "definition", "kind": definitions[name]} if name in definitions else {})})
    result = {"error": error, "keys": keys, "differs": changed + missing, "checkedAt": ledger.now_iso(now)}
    if changed + missing and (note := _drift_note(rule, tenant, env)):
        result["changedBy"] = note
        for entry in keys:
            if entry["state"] in ("drifted", "missing"):
                entry["reason"] = note
    task_id = record.get("lastSync", {}).get("taskId")
    with _compare_lock:
        prev = _compare_cache.get(cache_key)
        # A slower read that began earlier must not replace a newer one.
        if prev is None or prev[1] != task_id or prev[0] <= now:
            _compare_cache[cache_key] = (now, task_id, result)
    return result


def compare_all(rules: list[dict], tenant: str, records: list[dict]) -> None:
    """
    Bring every target's comparison into the cache before the views are built.
    Targets already compared answer at once (refreshed behind if stale); the
    rest are read together, so a sink that is slow to answer (or unreachable)
    delays the list by its own wait, not by the sum of everyone's.
    """
    pairs = [(rule, rec) for rule in rules for rec in records if rec.get("datasource") == _rule_identity(rule)]
    cold = []
    for rule, rec in pairs:
        with _compare_lock:
            hit = _compare_cache.get(_cache_key(rule, tenant, rec))
        if _usable(hit, rec):
            compare(rule, tenant, rec)
        else:
            cold.append((rule, rec))
    if not cold:
        return
    with ThreadPoolExecutor(max_workers=min(8, len(cold)), thread_name_prefix="ui_compare") as pool:
        list(pool.map(lambda p: compare(p[0], tenant, p[1]), cold))


def _drift_marker(tenant: str, rule: dict, env: str, differs: bool) -> str | None:
    """Remember when drift was first seen, and emit DriftDetected once per episode."""
    try:
        r = ledger._redis()
        key = f"vt:ui:drift:{tenant}:{_rule_identity(rule)}:{env}"
        if not differs:
            r.delete(key)
            return None
        since = ledger.now_iso()
        if r.set(key, since, nx=True):
            ledger.record_event(
                tenant=tenant, reason="DriftDetected", warning=True, rule=rule_name(rule), env=env,
                message=f"current state in {sink_type(rule)} differs from Git",
            )
            return since
        return r.get(key)
    except Exception:
        return None


def target_view(rule: dict, tenant: str, record: dict, *, recent_tasks: list[dict]) -> dict[str, Any]:
    record = current_record(rule, record)
    env = record["env"]
    # An environment no branch feeds any more (the rule changed after it wrote it) is not compared with the rule's
    # destination: that would call it drifted for ever. It is shown, with its history and keys, as no longer synced.
    fed = bool(repo_scope.branch_for(rule, env))
    cmp = compare(rule, tenant, record) if fed else None
    last_sync = record.get("lastSync") or None
    target: dict[str, Any] = {
        "env": env,
        "repository": record.get("repository", ""),
        "ref": record.get("ref", ""),
        "destination": destination(rule, tenant, env),
        "revision": record.get("revision") or None,
        "commitMessage": record.get("commitMessage") or None,
        "author": record.get("author") or None,
        "keyCount": len(record.get("desired", {})),
        **({"lastPolledAt": cmp["checkedAt"]} if cmp else {}),
        **({"lastSync": last_sync} if last_sync else {}),
    }
    # A sync for this environment that is still running supersedes the last finished one.
    running = next((t for t in recent_tasks if t.get("env") == env and ledger.is_active(t)), None)
    if running:
        target["lastSync"] = {
            "taskId": running["taskId"], "state": running["state"], "trigger": running["trigger"],
            "startedAt": running["createdAt"], "written": 0, "pruned": 0, "message": running.get("message", ""),
        }

    if cmp is None:
        _drift_marker(tenant, rule, env, False)
        target.update(drift="not_watched", notFed=repo_scope.nothing_feeds(rule, env))
        return target
    if cmp["error"]:
        target.update(drift="unknown", driftMessage=cmp["error"])
        return target
    if not cmp["differs"]:
        _drift_marker(tenant, rule, env, False)
        target["drift"] = "in_sync"
        return target

    since = _drift_marker(tenant, rule, env, True)
    target.update(driftedKeys=cmp["differs"], driftDetectedAt=since)
    heal_running = running is not None and running.get("trigger") == "self_heal"
    last_heal = next((t for t in recent_tasks if t.get("env") == env and t.get("trigger") == "self_heal"), None)
    if heal_running:
        target["drift"] = "healing"
    elif last_heal and last_heal.get("state") == "FAILED" and since and last_heal.get("finishedAt", "") >= since:
        target.update(drift="heal_failed", driftMessage=last_heal.get("message"))
    else:
        target["drift"] = "drifted"
    return target


def produced_envs(rule: dict) -> dict[str, str]:
    """The environments the rule says it produces, and the branch that feeds each: every branch_map value, every
    file_path_map environment. With branch_as_env the environment of the rule's own branch (the others depend on
    which branches exist, which Git says, not the rule). A rule that names none of these is refused when it is loaded
    (rule_layers.refusal), so there is no "default" to produce. Written or not: the first sync of one writes it."""
    out: dict[str, str] = {}
    for branch, env in sorted((rule.get("branch_map") or {}).items()):
        out.setdefault(env, branch)
    own = repo_scope.own_branch(rule)
    for env in sorted(rule.get("file_path_map") or {}):
        out.setdefault(env, own)
    if rule.get("branch_as_env"):
        out.setdefault(own or str(rule.get("branch") or "main"), own or str(rule.get("branch") or "main"))
    return {env: branch for env, branch in out.items() if branch and repo_scope.branch_for(rule, env)}


def unsynced_target(rule: dict, tenant: str, env: str, branch: str) -> dict[str, Any]:
    """An environment the rule produces and has never written: shown so a first sync can be started from the page."""
    repos = list(rule.get("repositories") or [])
    repo = ledger.repo_name(rule["repo_url"]) if rule.get("repo_url") else (repos[0] if len(repos) == 1 else "")
    return {
        "env": env,
        "repository": repo,
        "ref": branch,
        "destination": destination(rule, tenant, env),
        "keyCount": 0,
        "drift": "missing",
        "fedBy": branch,
    }


# A rule's built view is kept while nothing it was built from changed. The key is the rule, the tenant and the time of
# the comparison of each environment; the entry holds the very records and tasks it was built from, and is used only for
# the same ones (the snapshot hands out the same objects until a write), and for VIEW_SECONDS, since a task that has not
# finished counts as stopped after a quarter of an hour.
VIEW_SECONDS = 5.0
VIEW_ENTRIES = 512
_views: "OrderedDict[tuple, tuple[float, list, list, dict]]" = OrderedDict()
_views_lock = threading.Lock()


def forget_views() -> None:
    with _views_lock:
        _views.clear()


def _kept_view(rule: dict, tenant: str, mine: list[dict], rule_tasks: list[dict]) -> tuple[tuple, dict | None]:
    with _compare_lock:
        read_at = tuple((rec.get("env"), (_compare_cache.get(_cache_key(rule, tenant, rec)) or (0.0,))[0]) for rec in mine)
    key = (tenant, hashlib.sha1(json.dumps(rule, sort_keys=True, default=str).encode()).hexdigest(), read_at)
    with _views_lock:
        held = _views.get(key)
        if held and time.monotonic() - held[0] < VIEW_SECONDS and len(held[1]) == len(mine) and len(held[2]) == len(rule_tasks) \
                and all(a is b for a, b in zip(held[1], mine)) and all(a is b for a, b in zip(held[2], rule_tasks)):
            _views.move_to_end(key)
            return key, held[3]
    return key, None


def _keep_view(key: tuple, mine: list[dict], rule_tasks: list[dict], view: dict) -> None:
    with _views_lock:
        _views[key] = (time.monotonic(), mine, rule_tasks, view)
        _views.move_to_end(key)
        while len(_views) > VIEW_ENTRIES:
            _views.popitem(last=False)


def _copy_of(view: dict) -> dict:
    """The view for one caller: the targets are theirs to mark (fedBy, notFed), the rest is shared."""
    return {**view, "targets": [dict(target) for target in view["targets"]]}


def rule_view(rule: dict, tenant: str, records: list[dict], tasks: list[dict]) -> dict[str, Any]:
    name = rule_name(rule)
    rule_tasks = [t for t in tasks if t.get("rule") == name]
    mine = [rec for rec in sorted(records, key=lambda r: r.get("env", "")) if rec.get("datasource") == _rule_identity(rule)]
    key, kept = _kept_view(rule, tenant, mine, rule_tasks)
    if kept is not None:
        return _copy_of(kept)
    view = _build_rule_view(rule, tenant, mine, rule_tasks)
    _keep_view(key, mine, rule_tasks, view)
    return _copy_of(view)


def _build_rule_view(rule: dict, tenant: str, mine: list[dict], rule_tasks: list[dict]) -> dict[str, Any]:
    targets = []
    for rec in mine:
        # Every file it was synced from is one the rule no longer reads (its file_name changed since, with no push):
        # it reads as an environment the rule produces and has not written yet.
        branch = repo_scope.branch_for(rule, rec.get("env", ""))
        if branch and ledger.entries_of(rec) and not ledger.entries_of(current_record(rule, rec)):
            targets.append(unsynced_target(rule, tenant, rec["env"], branch))
        else:
            targets.append(target_view(rule, tenant, rec, recent_tasks=rule_tasks))
    written = {rec.get("env") for rec in mine}
    targets += [unsynced_target(rule, tenant, env, branch) for env, branch in produced_envs(rule).items() if env not in written]
    return {**rule_base(rule, tenant), "targets": targets}


def refused_view(rule: dict, tenant: str, why: str) -> dict[str, Any]:
    """A rule that names no environments, refused when it was loaded: nothing runs it, so it has no environments and no
    actions; the page says why."""
    return {**rule_base(rule, tenant), "targets": [], "refused": why, "canSync": False}


def key_entries(rule: dict, tenant: str, record: dict) -> list[dict[str, Any]]:
    cmp = compare(rule, tenant, record)
    if cmp["error"]:
        raise RuntimeError(cmp["error"])
    return cmp["keys"]


def public_task(task: dict) -> dict:
    """Drop the recorder's private fields before sending a task to the UI."""
    out = {k: v for k, v in task.items() if not k.startswith("_") and k != "tenant"}
    if out.get("state") in ledger.ACTIVE_STATES and not ledger.is_active(task):
        out.update(state="FAILED", message="no result recorded — the worker stopped before the task finished")
    return out
