"""
app/pipeline/sinks/strategies/helm/unchanged.py
─────────────────────────────────────────────────
Whether a Helm release already is what a sync would make it, so that no new revision is made for nothing.

A release is left alone only when all of these hold (HelmSink checks them in this order):

  1. its newest revision is "deployed";
  2. it is on the chart that is configured, when the version is pinned or the chart is a local directory;
  3. varTrack applied it the same way last time: a digest of the chart, the flags and the target, kept in Redis
     only after an upgrade that succeeded;
  4. it holds Git's values.

Anything that cannot be read means an upgrade.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

KEY_PREFIX = "vt:helm-applied:"
TTL_SECONDS = 90 * 24 * 3600      # renewed by every upgrade: a release nobody has upgraded for 90 days is forgotten

# A chart version that names one version. "^1.2" or "1.x" is a range: helm picks a version of it on each run.
_EXACT_VERSION = re.compile(r"v?\d+\.\d+\.\d+([-+][0-9A-Za-z.+-]+)?")


def newest_revision(helm: str, release: str, namespace: str, kubeconfig: str | None,
                    context: str | None) -> dict | None:
    """What `helm history` says about the release's newest revision (revision, status, chart), or None when there is
    no such release. RuntimeError when helm cannot say."""
    cmd = [helm, "history", release, "--namespace", namespace, "--max", "1", "--output", "json"]
    if kubeconfig:
        cmd += ["--kubeconfig", kubeconfig]
    if context:
        cmd += ["--kube-context", context]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        if "release: not found" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip() or f"helm history exited {result.returncode}")
    revisions = json.loads(result.stdout or "[]") or []
    return max(revisions, key=lambda r: int(r.get("revision", 0))) if revisions else None


def configured_chart(chart: str | None, chart_version: str) -> str | None:
    """The "name-version" `helm history` shows for the chart that is configured, or None when it cannot be told: a
    remote chart whose version is not pinned (or is a range)."""
    if not chart:
        return None
    if os.path.isdir(chart):
        meta = _chart_yaml(chart)
        return f"{meta['name']}-{meta['version']}" if meta else None
    version = (chart_version or "").strip()
    if not _EXACT_VERSION.fullmatch(version):
        return None
    name = chart.rstrip("/").rsplit("/", 1)[-1]
    return f"{name}-{version}"


def same_chart(shown: str, configured: str) -> bool:
    """`helm history` shows a chart's version as its Chart.yaml writes it, so "v1.2.3" may be shown as "1.2.3"."""
    name, _, version = configured.rpartition("-")
    return shown in (configured, f"{name}-{version.removeprefix('v')}")


def _chart_yaml(directory: str) -> dict | None:
    import yaml

    try:
        with open(os.path.join(directory, "Chart.yaml"), encoding="utf-8") as fh:
            meta = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(meta, dict) or not meta.get("name") or not meta.get("version"):
        return None
    return meta


def _files_digest(path: str) -> str:
    """The contents of a local chart (a directory, or a packaged .tgz): a template edited in place is a change."""
    digest = hashlib.sha256()
    if os.path.isfile(path):
        files = [("", path)]
    else:
        files = sorted(
            (os.path.relpath(os.path.join(root, name), path).replace(os.sep, "/"), os.path.join(root, name))
            for root, _dirs, names in os.walk(path) for name in names)
    for relative, full in files:
        digest.update(relative.encode("utf-8") + b"\0")
        with open(full, "rb") as fh:
            digest.update(hashlib.sha256(fh.read()).digest())
    return digest.hexdigest()


def settings_digest(inputs: dict[str, Any]) -> str:
    """One digest of how a release is applied: what HelmSink was configured with, plus the files of a local chart."""
    payload = dict(inputs)
    chart = payload.get("chart_name")
    if chart and os.path.exists(chart):
        payload["chart_files"] = _files_digest(chart)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _key(datasource: str, namespace: str, release: str) -> str:
    return f"{KEY_PREFIX}{datasource}:{namespace}/{release}"


def _client() -> Any:
    from app.ui import ledger
    return ledger._redis()


def applied_digest(datasource: str, namespace: str, release: str) -> str | None:
    """The digest the last successful upgrade of the release recorded, or None when there is none or it cannot be read."""
    try:
        return _client().get(_key(datasource, namespace, release))
    except Exception as exc:
        logger.warning("helm: the record of how %s was applied could not be read (%s); upgrading", release, exc)
        return None


def record_applied(datasource: str, namespace: str, release: str, digest: str) -> None:
    """Remember how the release was just applied. Only after an upgrade that succeeded."""
    try:
        _client().set(_key(datasource, namespace, release), digest, ex=TTL_SECONDS)
    except Exception as exc:
        logger.warning("helm: how %s was applied could not be recorded (%s); it will be upgraded next time",
                       release, exc)
