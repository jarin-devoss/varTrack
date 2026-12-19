"""
app/pipeline/sinks/sql_shape.py
───────────────────────────────
The shape of a SQL database as rows, and what changed between two of them.

A shape is what a sync leaves in the history table's fingerprint row (canonical JSON): the base tables, their columns,
indexes and constraints. Views are not in it (a view has its own drift), and neither are the tables an extension made.

    {"tables":      {"users": {}},
     "columns":     {"users.email": {"type": "character varying(255)", "null": false, "default": null}},
     "indexes":     {"users_email": {"table": "users", "def": "CREATE UNIQUE INDEX ...", "valid": true}},
     "constraints": {"users.users_pkey": {"table": "users", "def": "PRIMARY KEY (id)"}}}

``diff`` says, in one (name, why) pair for each object, what is not as the last sync left it.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from typing import Optional

KINDS = ("tables", "columns", "indexes", "constraints")
CAP = 50                                    # pairs a report holds before it says "and N more"
_OUTSIDE = "outside varTrack"


def empty() -> dict[str, dict]:
    return {kind: {} for kind in KINDS}


def canonical(shape: dict) -> str:
    """The same database always gives the same text."""
    return json.dumps(shape, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(shape: dict) -> str:
    return hashlib.sha256(canonical(shape).encode("utf-8")).hexdigest()


def parse(text: str) -> Optional[dict]:
    """The shape a fingerprint row holds, or None for one an older release wrote (a hash and no rows)."""
    if not text:
        return None
    try:
        shape = json.loads(text)
    except ValueError:
        return None
    if not isinstance(shape, dict) or not all(isinstance(shape.get(kind), dict) for kind in KINDS):
        return None
    return shape


def _table_of(kind: str, name: str, entry: dict) -> str:
    if kind == "tables":
        return name
    if kind == "columns":
        return name.rsplit(".", 1)[0]
    return str(entry.get("table", ""))


def _column_changes(was: dict, now: dict) -> str:
    said = []
    if was.get("type") != now.get("type"):
        said.append(f"{was.get('type')} → {now.get('type')}")
    if was.get("null") != now.get("null"):
        said.append("now accepts NULL" if now.get("null") else "now NOT NULL")
    if was.get("default") != now.get("default"):
        said.append(f"default {was.get('default') if was.get('default') is not None else 'none'} → "
                    f"{now.get('default') if now.get('default') is not None else 'none'}")
    return ", ".join(said)


def diff(kept: dict, live: dict, cap: int = CAP) -> list[tuple[str, str]]:
    """(name, why) of every object of *live* that is not as *kept* has it, in the order tables, columns, indexes and
    constraints, each by name. At most *cap* pairs, then one that says how many more."""
    pairs: list[tuple[str, str]] = []
    gone_or_new = set(kept["tables"]) ^ set(live["tables"])
    for kind, word in (("tables", "table"), ("columns", "column"), ("indexes", "index"), ("constraints", "constraint")):
        before, after = kept[kind], live[kind]
        for name in sorted(set(before) | set(after)):
            entry = after.get(name, before.get(name, {}))
            if kind != "tables" and _table_of(kind, name, entry) in gone_or_new:
                continue                        # the table says it: its columns and indexes are not news
            if kind == "indexes" and name in after and after[name].get("valid") is False:
                pairs.append((name, "index is not valid"))
            elif name not in before:
                pairs.append((name, f"{word} added {_OUTSIDE}"))
            elif name not in after:
                pairs.append((name, f"{word} dropped {_OUTSIDE}"))
            elif before[name] != after[name]:
                if kind == "columns":
                    pairs.append((name, f"column changed {_OUTSIDE}: {_column_changes(before[name], after[name])}"))
                else:
                    pairs.append((name, f"{word} changed {_OUTSIDE}"))
    if len(pairs) > cap:
        more = len(pairs) - cap
        pairs = pairs[:cap] + [("…", f"and {more} more")]
    return pairs


def summary(pairs: list[tuple[str, str]], names: int = 4) -> str:
    """The pairs as the few words a sync's note holds."""
    held = [pair for pair in pairs if pair[0] != "…"]
    unlisted = sum(int(why.split()[1]) for name, why in pairs if name == "…")
    shown = [name for name, _ in held[:names]]
    rest = len(held) - len(shown) + unlisted
    return ", ".join(shown) + (f" and {rest} more" if rest > 0 else "")


# ── What a migration says it leaves or removes ───────────────────────────────

OBJECT_KINDS = ("tables", "columns", "indexes", "constraints", "views")
_WORD = {"tables": "table", "columns": "column", "indexes": "index", "constraints": "constraint", "views": "view"}


def word(kind: str) -> str:
    return _WORD[kind]


def find(shape: dict, views: Collection[str], kind: str, name: str) -> Optional[dict]:
    """What the database holds under *name*: its entry in the shape ({} for a table or a view), or None. An index is
    named by itself, or as MySQL names it in the shape, table.index."""
    if kind == "views":
        return {} if name in views else None
    if kind == "indexes":
        for key, entry in shape["indexes"].items():
            if key == name or key.endswith("." + name) and "." not in name:
                return entry
        return None
    return shape[kind].get(name)
