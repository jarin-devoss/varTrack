"""
app/pipeline/sinks/helm.py
───────────────────────────
Helm sink — registered as "helm" by IFactory.

VarTrack labels are passed as Helm release annotations so every
managed release is stamped identically to other tools:

    helm upgrade --install payments ./chart \
      --set-string "commonAnnotations.app\\.kubernetes\\.io/managed-by=vartrack" \
      --set-string "commonAnnotations.vartrack\\.io/tenant=acme" \
      ...

A release that already is what the sync would make it is not upgraded (strategies/helm/unchanged.py), so a
push that changes nothing makes no new revision.

For values_file strategy the labels are written as a top-level
``_vartrack`` block in the values YAML:

    _vartrack:
      app.kubernetes.io/managed-by: vartrack
      vartrack.io/tenant: acme
      ...
"""
from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Collection
from typing import Any, TYPE_CHECKING

from app.pipeline.sinks.base import BaseSink, Plan
from app.pipeline.sinks.labels import VarTrackLabels
from app.pipeline.sinks.key_formatter import resolve_destination
from app.parsers import formats
from app.pipeline.sinks.strategies.helm import (
    HelmWriteStrategy, ValuesFileStrategy, get_strategy, is_release, unchanged, values_file_problem,
)
from app.pipeline.sinks.strategies.helm.values_file import values_tree
from app.utils.enums.sync_mode import SyncMode

if TYPE_CHECKING:
    from app.pipeline.sinks.settings import Settings

logger = logging.getLogger(__name__)


class HelmSink(BaseSink):
    object_name = "release"

    @classmethod
    def compares_first(cls, settings: Any, rule_config: dict) -> bool:
        # A release: every upgrade is a new revision. A values file is rewritten, which costs nothing.
        return is_release(str(settings.get("upgrade_strategy") or ""))

    def __init__(
        self,
        *,
        name: str = "helm",
        settings: "Settings | None" = None,
        rule_config: dict | None = None,
        tenant_id: str = "default",
        **_kwargs: Any,
    ) -> None:
        from app.pipeline.sinks.settings import Settings

        s    = settings or Settings.of("helm")
        rule = rule_config or {}
        self._tenant_id      = tenant_id
        self._release_name   = s.get("release_name", "vartrack")
        # destination_template: release name template, e.g. "app-{env}".
        # Takes precedence over release_name when set.
        self._dest_tpl = rule.get("destination_template", "")
        self._namespace    = s.get("namespace", "default")
        self._chart        = s.get("chart_name")
        self._kubeconfig   = s.get("kubeconfig_path")
        self._context      = s.get("context")
        # Flags go to helm's argv: the operator's, from the datasource block alone.
        self._extra_flags  = s.get("extra_flags") or []

        strategy_name: str = str(s.get("upgrade_strategy") or "values_file").lower()
        self._strategy: HelmWriteStrategy = get_strategy(strategy_name, s, rule)
        self._chart_version = str(s.get("chart_version") or "")
        # How a release is applied: one digest of it says whether the last upgrade was the same one.
        self._apply_inputs = {
            "chart_name": self._chart, "chart_version": self._chart_version,
            "chart_repo": str(s.get("chart_repo") or ""), "strategy": strategy_name,
            "helm_values_mode": str(rule.get("helm_values_mode") or "set").lower(),
            "wait": bool(s.get("wait", False)), "wait_timeout": s.seconds("wait_timeout"),
            "atomic": bool(s.get("atomic", False)), "force": bool(s.get("force", False)),
            "cleanup_on_fail": bool(s.get("cleanup_on_fail", False)), "no_hooks": bool(s.get("no_hooks", False)),
            "max_history": int(s.get("max_history", 10)), "extra_flags": [str(f) for f in self._extra_flags],
            "namespace": self._namespace, "context": self._context or "", "kubeconfig": self._kubeconfig or "",
        }
        # The values a read before the write (the change log) got, used once by that write.
        self._seen: dict[str, dict[str, str]] = {}
        # A rule a repository's vartrack.json gave a second environment is met here: rule_layers saw it without.
        if isinstance(self._strategy, ValuesFileStrategy) and (why := values_file_problem(rule, self._strategy)):
            raise ValueError(why)

    def _write(
        self,
        *,
        flat_data: dict[str, str],
        sync_mode: SyncMode,
        datasource: str,
        env: str,
        repo: str,
        branch: str,
        commit_sha: str,
        file_path: str,
        labels: VarTrackLabels,
        total_sources: int,
        data: Any = None,
        source_text: str = "",
    ) -> dict[str, Any]:
        seen = self._seen.pop(env, None)
        release_name = self._release_of(env)
        releases = not isinstance(self._strategy, ValuesFileStrategy)
        # GIT_SMART_REPAIR: what the release (or values file) already holds is not applied again, so a sync that
        # changes nothing is not a new release revision.
        if releases and sync_mode == SyncMode.GIT_SMART_REPAIR:
            plan = self._release_plan(flat_data, env, datasource, release_name, seen)
        else:
            plan = self._plan_object(flat_data, sync_mode, lambda: self._held_values(flat_data, env, seen))
        outcome = {"unchanged": plan.unchanged, **({"note": plan.note} if plan.note else {}),
                   **({"sync_mode": plan.mode} if plan.mode else {})}
        if not plan.write:
            return {"written": 0, **outcome}

        # Inject VarTrack annotations into the flat_data under a reserved prefix
        # so strategies can attach them appropriately (--set or values block)
        annotated_data = {**flat_data}
        for k, v in labels.as_helm_annotations().items():
            annotated_data[f"_vartrack.{k}"] = v

        digest = unchanged.settings_digest(self._apply_inputs) if releases else ""
        result = self._strategy.apply(
            flat_data=annotated_data,
            release_name=release_name,
            namespace=self._namespace,
            chart=self._chart,
            kubeconfig=self._kubeconfig,
            context=self._context,
            extra_flags=self._extra_flags,
            dry_run=False,
            values=values_tree(data, flat_data, file_path=file_path, source_text=source_text),
            env=env,
            source_text=source_text,
        )
        if releases:
            unchanged.record_applied(datasource, self._namespace, release_name, digest)
        return {**result, **outcome}

    def _release_of(self, env: str) -> str:
        return (resolve_destination(self._dest_tpl, tenant=self._tenant_id, env=env)
                if self._dest_tpl else self._release_name)

    def _release_plan(self, flat_data: dict[str, str], env: str, datasource: str, release: str,
                      seen: "dict[str, str] | None") -> Plan:
        """Write nothing when the release already is what this sync would make it (strategies/helm/unchanged.py);
        write everything when it is not, or when that cannot be told."""
        try:
            newest = unchanged.newest_revision(
                self._helm_binary(), release, self._namespace, self._kubeconfig, self._context)
            why = self._why_upgrade(newest, datasource, release)
            if not why and newest:
                held = self._held_values(flat_data, env, seen)
                if held is not None and {k: str(v) for k, v in held.items()} == \
                        {k: str(v) for k, v in flat_data.items()}:
                    return Plan({}, len(flat_data), f"release {release} left at revision {newest['revision']}")
                why = "its values differ from Git's"
        except Exception as exc:
            from app import errors
            told = errors.public(exc, doing=f"read release {release}", store="Helm")
            return Plan(flat_data, 0, f"could not read the release: {told}; upgraded", SyncMode.GIT_UPSERT_ALL.name)
        logger.info("HelmSink: upgrading %s: %s", release, why)
        return Plan(flat_data)

    def _why_upgrade(self, newest: "dict | None", datasource: str, release: str) -> str:
        """Why the release has to be upgraded whatever it holds, or "" when only its values are left to compare."""
        if newest is None:
            return "it is not installed"
        if str(newest.get("status", "")).lower() != "deployed":
            return f"its last revision is {newest.get('status')}"
        configured = unchanged.configured_chart(self._chart, self._chart_version)
        if configured and not unchanged.same_chart(str(newest.get("chart", "")), configured):
            return f"it is on chart {newest.get('chart')}, not {configured}"
        if unchanged.applied_digest(datasource, self._namespace, release) != \
                unchanged.settings_digest(self._apply_inputs):
            return "it was applied with other settings, or there is no record of how it was applied"
        return ""

    def _held_values(self, desired: dict[str, str], env: str,
                     seen: "dict[str, str] | None" = None) -> "dict[str, str] | None":
        """What the release (or values file) holds of the values this sink sets, to compare with *desired*: None
        when there is no values file yet. The labels VarTrack stamps are not values. A release applied with
        --reuse-values keeps values other tools set, which are not ours to compare."""
        if isinstance(self._strategy, ValuesFileStrategy):
            return self._strategy.stored(env)
        flat = seen if seen is not None else self._release_flat(env)
        held = {k: v for k, v in flat.items() if not k.startswith("commonAnnotations.")}
        return {k: v for k, v in held.items() if k in desired} if getattr(self._strategy, "_reuse_values", False) else held

    def _release_flat(self, env: str) -> "dict[str, str]":
        """The release's values as flat keys, written the way they were passed: typed values and lists from a values
        file (helm_values_mode "file"), or what --set made of each text."""
        values = self._release_values(env)
        if getattr(self._strategy, "_values_mode", "") == "file":
            return formats.flat(values)
        return _flatten(values)

    def close(self) -> None:
        pass

    def read_values(
        self,
        keys: "Collection[str]",
        datasource: str,
        env: str,
    ) -> "dict[str, str]":
        """
        Read the values currently set on the release (or values file) for *env*.
        Never raises: stage_sync calls this before every write for the change-log.
        """
        if not keys:
            return {}
        try:
            if isinstance(self._strategy, ValuesFileStrategy):
                flat = self._strategy.stored(env)
                if flat is None:
                    return {}
            else:
                flat = self._seen[env] = self._release_flat(env)
        except Exception as exc:
            return self._read_failed(exc, "HelmSink.read_values")
        return {k: flat[k] for k in keys if k in flat}

    @staticmethod
    def _helm_binary() -> str:
        # Which program runs is the operator's choice (HELM_BINARY), never a rule's.
        return os.getenv("HELM_BINARY", "") or shutil.which("helm") or "helm"

    def _release_values(self, env: str) -> dict:
        import json
        import subprocess

        cmd = [self._helm_binary(), "get", "values", self._release_of(env), "--namespace", self._namespace, "--output", "json"]
        if self._kubeconfig:
            cmd += ["--kubeconfig", self._kubeconfig]
        if self._context:
            cmd += ["--kube-context", self._context]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            if "not found" in result.stderr:
                return {}
            raise RuntimeError(result.stderr.strip() or f"helm get values exited {result.returncode}")
        return json.loads(result.stdout or "null") or {}


def _scalar(value: Any) -> str:
    # --set types "true"/"false"/"null" (and integers): render them back the way they were written.
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _flatten(node: Any, prefix: str = "") -> dict[str, str]:
    """{"a": {"b": "c"}} → {"a.b": "c"}"""
    if not isinstance(node, dict):
        return {prefix: _scalar(node)} if prefix else {}
    out: dict[str, str] = {}
    for k, v in node.items():
        out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    return out
