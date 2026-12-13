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

For values_file strategy the labels are written as a top-level
``_vartrack`` block in the values YAML:

    _vartrack:
      app.kubernetes.io/managed-by: vartrack
      vartrack.io/tenant: acme
      ...
"""
from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any, TYPE_CHECKING

from app.pipeline.sinks.base import BaseSink
from app.pipeline.sinks.labels import VarTrackLabels
from app.pipeline.sinks.key_formatter import resolve_destination
from app.parsers import formats
from app.pipeline.sinks.strategies.helm import get_strategy, HelmWriteStrategy, ValuesFileStrategy, values_file_problem
from app.pipeline.sinks.strategies.helm.values_file import values_tree
from app.utils.enums.sync_mode import SyncMode

if TYPE_CHECKING:
    from app.pipeline.sinks.settings import Settings

logger = logging.getLogger(__name__)


class HelmSink(BaseSink):
    object_name = "release"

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
        # GIT_SMART_REPAIR: values the release (or values file) already holds are not applied again, so a
        # sync that changes nothing is not a new release revision.
        plan = self._plan_object(flat_data, sync_mode, lambda: self._held_values(flat_data, env))
        outcome = {"unchanged": plan.unchanged, **({"note": plan.note, "sync_mode": plan.mode} if plan.note else {})}
        if not plan.write:
            return {"written": 0, **outcome}

        # Inject VarTrack annotations into the flat_data under a reserved prefix
        # so strategies can attach them appropriately (--set or values block)
        annotated_data = {**flat_data}
        for k, v in labels.as_helm_annotations().items():
            annotated_data[f"_vartrack.{k}"] = v

        release_name = (
            resolve_destination(self._dest_tpl, tenant=self._tenant_id, env=env)
            if self._dest_tpl
            else self._release_name
        )
        return {**self._strategy.apply(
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
        ), **outcome}

    def _held_values(self, desired: dict[str, str], env: str) -> "dict[str, str] | None":
        """What the release (or values file) holds of the values this sink sets, to compare with *desired*: None
        when there is no values file yet. The labels VarTrack stamps are not values. A release applied with
        --reuse-values keeps values other tools set, which are not ours to compare."""
        if isinstance(self._strategy, ValuesFileStrategy):
            return self._strategy.stored(env)
        held = {k: v for k, v in self._release_flat(env).items() if not k.startswith("commonAnnotations.")}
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
                flat = self._release_flat(env)
        except Exception as exc:
            return self._read_failed(exc, "HelmSink.read_values")
        return {k: flat[k] for k in keys if k in flat}

    def _release_values(self, env: str) -> dict:
        import json
        import os
        import shutil
        import subprocess

        release = (
            resolve_destination(self._dest_tpl, tenant=self._tenant_id, env=env)
            if self._dest_tpl
            else self._release_name
        )
        helm = os.getenv("HELM_BINARY", "") or shutil.which("helm") or "helm"
        cmd = [helm, "get", "values", release, "--namespace", self._namespace, "--output", "json"]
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
