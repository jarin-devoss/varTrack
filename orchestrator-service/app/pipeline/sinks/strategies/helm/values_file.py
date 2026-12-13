"""
app/pipeline/sinks/strategies/helm/values_file.py
───────────────────────────────────────────────────
ValuesFileStrategy — writes a Helm values YAML.

No helm CLI or cluster access required.  Downstream tooling picks the file
up and drives the actual release.

The values are the file's own, as it parsed: an int stays an int, false stays a
boolean and a list stays a list, so a chart reads them as it would from Git.
A KEY=value or INI file has only text, and is nested by its dotted keys:

    image.tag=1.25          image:
    replicaCount=3     →      tag: '1.25'
                            replicaCount: '3'

``{env}`` in values_file_path gives each environment its own file.

VarTrack labels (keys prefixed with ``_vartrack.``) are written as a
top-level ``_vartrack`` block so the values file is self-documenting:
    _vartrack:
      app.kubernetes.io/managed-by: vartrack
      vartrack.io/tenant: acme
      ...
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.parsers import formats
from app.pipeline.sinks.strategies.helm.base import HelmWriteStrategy
from app.utils import atomic_file

logger = logging.getLogger(__name__)

ENV = "{env}"
_META = "_vartrack."


def values_tree(data: Any, flat_data: dict[str, str], *, file_path: str = "", source_text: str = "") -> dict:
    """The file as a values file holds it: a map, with its numbers, booleans and lists. *data* is the file in the shape
    it parsed to; None when only the flat keys are known."""
    if data is None:
        tree = formats.nest(flat_data)
    else:
        family = formats.source_format(source_text, file_path) if source_text else ""
        if family in ("kv", "ini"):
            tree = formats.nest(formats.flat(data))
        elif family == "hcl":
            tree = formats.clean_hcl(data)
        else:
            tree = data
    return tree if isinstance(tree, dict) else {str(i): item for i, item in enumerate(tree)}


def _under(node: Any, prefix: str) -> dict:
    """The part of *node* whose flat keys start with *prefix* (which ends in "."), with the prefix taken off."""
    items = node.items() if isinstance(node, dict) else enumerate(node)
    out: dict = {}
    for key, value in items:
        path = f"{key}."
        if path == prefix:
            if isinstance(value, dict):
                out.update(value)
            elif isinstance(value, list):
                out.update({str(i): item for i, item in enumerate(value)})
        elif path.startswith(prefix):                      # one key that holds the prefix and more: "app.name"
            out[str(key)[len(prefix):]] = value
        elif prefix.startswith(path) and isinstance(value, (dict, list)):
            out.update(_under(value, prefix[len(path):]))
    return out


def render_values(tree: dict, source_text: str = "") -> str:
    """*tree* as YAML, read back to check it (formats.Unrenderable names the key that would not read as it was)."""
    return formats.render(formats.TARGETS["yaml"], tree, source_text=source_text)


class ValuesFileStrategy(HelmWriteStrategy):

    def __init__(self, values_file_path: str, values_prefix: str = "") -> None:
        self._path   = values_file_path
        self._prefix = values_prefix.rstrip(".") + "." if values_prefix else ""

    def path_for(self, env: str) -> str:
        """The values file of *env*. An environment's name is one part of the path, never a way out of it."""
        name = re.sub(r"[^\w.\-]", "_", env)
        return self._path.replace(ENV, "_" if name in ("", ".", "..") else name)

    def apply(
        self,
        flat_data: dict[str, str],
        release_name: str,
        namespace: str,
        chart: str | None,
        kubeconfig: str | None,
        context: str | None,
        extra_flags: list[str],
        dry_run: bool,
        *,
        values: dict | None = None,
        env: str = "",
        source_text: str = "",
    ) -> dict[str, Any]:
        # Separate VarTrack meta keys from real data
        vt_keys   = {k: v for k, v in flat_data.items() if k.startswith(_META)}
        data_keys = {k: v for k, v in flat_data.items() if not k.startswith(_META)}

        tree = values if values is not None else values_tree(None, data_keys)
        if self._prefix:
            tree = _under(tree, self._prefix)
            data_keys = {k: v for k, v in data_keys.items() if k.startswith(self._prefix)}

        # Write _vartrack block with labels stripped of the leading prefix
        if vt_keys:
            tree = {**tree, "_vartrack": {k[len(_META):]: v for k, v in vt_keys.items()}}

        content = render_values(tree, source_text)
        path = self.path_for(env)

        if dry_run:
            logger.info("ValuesFileStrategy dry_run: would write %d keys to %s", len(data_keys), path)
            return {"written": len(data_keys), "dry_run": True}

        # replaced, not rewritten: helm (or anything watching the file) never reads a half-written values file
        atomic_file.write_atomic(path, content)

        logger.info("ValuesFileStrategy: wrote %d keys to %s", len(data_keys), path)
        return {"written": len(data_keys)}

    def stored(self, env: str) -> "dict[str, str] | None":
        """The flat keys *env*'s values file holds, under the names Git's file has; None when there is no file."""
        try:
            with open(self.path_for(env), encoding="utf-8") as fh:
                text = fh.read()
        except FileNotFoundError:
            return None
        if not text.strip():
            return {}
        flat = formats.stored_flat(text, formats.TARGETS["yaml"])
        # The file holds keys without the values_prefix.
        return {self._prefix + k: v for k, v in flat.items() if not k.startswith(_META)}
