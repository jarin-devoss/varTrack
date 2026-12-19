"""Two databases side by side: what one holds that the other does not, in the drift report's words."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

LIMIT = 200                  # differences listed; the count says how many there are

_ORDER = ("migration", "table", "collection", "column", "index", "constraint", "validator", "view", "function")


def _rank(what: str) -> tuple[int, str]:
    kind = what.split(" ", 1)[0]
    return (_ORDER.index(kind) if kind in _ORDER else len(_ORDER), what)


def differences(a_name: str, a: Mapping[str, str], b_name: str, b: Mapping[str, str]) -> list[dict[str, str]]:
    """One entry for each object in one and not the other, or held differently: {object, state, message}. *state* is
    "only_a", "only_b" or "differs"."""
    out = []
    for what in sorted(set(a) | set(b), key=_rank):
        if what not in b:
            out.append({"object": what, "state": "only_a", "message": f"{what} is in {a_name} and not in {b_name}"})
        elif what not in a:
            out.append({"object": what, "state": "only_b", "message": f"{what} is in {b_name} and not in {a_name}"})
        elif a[what] != b[what]:
            out.append({"object": what, "state": "differs",
                        "message": f"{what} differs: {a[what] or 'no detail'} in {a_name}, {b[what] or 'no detail'} in {b_name}"})
    return out


def report(a_name: str, a: Mapping[str, str], b_name: str, b: Mapping[str, str]) -> dict[str, Any]:
    found = differences(a_name, a, b_name, b)
    return {"a": a_name, "b": b_name, "same": not found, "count": len(found), "objects": [len(a), len(b)],
            "differences": found[:LIMIT]}
