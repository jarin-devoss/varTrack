"""
app/utils/enums/apply_commit.py
───────────────────────────────
A rule's apply_commit, the proto enum vartrack.v1.ApplyCommit (enums/apply_commit.proto): which commit a push
to a branch applies.

  APPLY_COMMIT_NEWEST → ApplyCommit.NEWEST   (the default: an absent, empty or 0 value)
  APPLY_COMMIT_PUSHED → ApplyCommit.PUSHED

A value that is neither is refused (apply_commit_problem says why); it is never read as the default.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from vartrack.v1.enums import apply_commit_pb2

from app.utils.enums import proto_enum

_PREFIX = "APPLY_COMMIT_"
_PROTO = apply_commit_pb2.ApplyCommit

# The values a rule can name, in the order every message lists them.
VALUES = ("NEWEST", "PUSHED")

if TYPE_CHECKING:
    # built at run time from the generated module: not a class the checker can see
    ApplyCommit = Any
else:
    ApplyCommit = proto_enum("ApplyCommit", _PROTO, _PREFIX, __name__)


def _read(value: object) -> "ApplyCommit | None":
    """*value* as the proto enum, or None when it is not one of the proto's values."""
    if value is None:
        return ApplyCommit.NEWEST
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return ApplyCommit(value) if value in _PROTO.values() else None
    if isinstance(value, str):
        text = value.strip().upper()
        if not text:
            return ApplyCommit.NEWEST
        if text.isdigit():
            return _read(int(text))
        name = _PREFIX + text.removeprefix(_PREFIX)
        if name in _PROTO.keys():
            return ApplyCommit(_PROTO.Value(name))
    return None


def apply_commit_problem(value: object) -> str:
    """Why *value* is not an apply_commit, or "" when it is: absent, empty, 0, or NEWEST or PUSHED — by short name,
    by proto name (APPLY_COMMIT_PUSHED), in any case, or by number."""
    if _read(value) is not None:
        return ""
    shown = json.dumps(value, default=str)
    return f"apply_commit {shown} is not a value: use {' or '.join(VALUES)}"


def applies_newest(rule_config: dict) -> bool:
    """Whether a push to a branch applies the branch's newest commit. A value that is neither is a refused rule
    (rule_layers), which is not loaded: here it applies the pushed commit, which changes nothing."""
    return _read(rule_config.get("apply_commit")) == ApplyCommit.NEWEST
