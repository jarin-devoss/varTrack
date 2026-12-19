"""
app/pipeline/sinks/sql_definitions.py
─────────────────────────────────────
The ``definitions`` of a SQL schema file: views and functions, which are kept as state rather than as steps.

    definitions:
      active_users:
        view: SELECT id, email FROM users WHERE deleted_at IS NULL
      big_orders:
        view: SELECT id, user_id FROM orders WHERE order_total(id) > 1000
        uses: [order_total]

A migration runs once. A definition is made again whenever Git's text of it changes, so the file always says what the
database has. ``uses`` gives the order; without it, definitions go in name order.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from app.pipeline.sinks import sql_text

PREFIX = "definition:"                    # the history table's id of a definition: no migration id has a colon
HOW = "defined"                           # what its row's how says
KINDS = ("view", "function")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_FUNCTION = re.compile(r'^\s*create\s+or\s+replace\s+function\s+"?([a-z][a-z0-9_]*)"?\s*\(', re.IGNORECASE)


class DefinitionsError(ValueError):
    """The definitions section of a file the sink cannot read."""


@dataclass(frozen=True)
class Definition:
    name: str
    kind: str                              # "view" or "function"
    text: str                              # the query of a view, or the whole statement of a function
    uses: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return PREFIX + self.name

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def statement(self, qualified: str) -> str:
        """What is run: for a view, CREATE OR REPLACE VIEW over the query; a function is its own statement."""
        if self.kind == "function":
            return self.text
        return f"CREATE OR REPLACE VIEW {qualified} AS {self.text.strip().rstrip(';').rstrip()}"


def kind_of(text: str) -> str:
    """The kind of the definition a history row holds, from its text: a function is the whole statement."""
    return "function" if _FUNCTION.match(text) else "view"


def is_definition(record_id: str) -> bool:
    return record_id.startswith(PREFIX)


def name_of(record_id: str) -> str:
    return record_id[len(PREFIX):]


def parse(data: Any) -> list[Definition]:
    """The definitions of a file, in the order they are made: what one uses comes before it. Raises DefinitionsError
    for anything the sink would have to guess about."""
    section = data.get("definitions") if isinstance(data, dict) else None
    if section is None:
        return []
    if not isinstance(section, dict):
        raise DefinitionsError("definitions must be a section naming each view or function")
    found: dict[str, Definition] = {}
    for name in sorted(section, key=str):
        where, block = f"definitions.{name}", section[name]
        if not _NAME.match(str(name)):
            raise DefinitionsError(f"{where}: a definition is named like active_users")
        if not isinstance(block, dict):
            raise DefinitionsError(f"{where} must be a section with view or function")
        unknown = sorted(str(k) for k in block if k not in (*KINDS, "uses"))
        if unknown:
            raise DefinitionsError(f"{where}: unknown key {', '.join(unknown)} (known: view, function, uses)")
        given = [k for k in KINDS if k in block]
        if len(given) != 1:
            raise DefinitionsError(f"{where} has exactly one of view or function")
        kind = given[0]
        text = block[kind]
        if not isinstance(text, str) or not text.strip():
            raise DefinitionsError(f"{where}.{kind} is required")
        if kind == "function":
            said = _FUNCTION.match(text)
            if not said or said.group(1) != name:
                raise DefinitionsError(f"{where}.function must be a statement that begins CREATE OR REPLACE FUNCTION "
                                       f"{name}(")
        elif sql_text.first_word(text) == "create":
            raise DefinitionsError(f"{where}.view is the query itself: varTrack writes the CREATE OR REPLACE VIEW")
        engines = ("postgres",) if kind == "function" else ("postgres", "mysql")   # a function is Postgres's alone
        if any(len(sql_text.statements(text, engine)) != 1 for engine in engines):
            raise DefinitionsError(f"{where}.{kind} holds one statement")
        uses = block.get("uses") or []
        if not isinstance(uses, list) or not all(isinstance(u, str) for u in uses):
            raise DefinitionsError(f"{where}.uses must be a list of definition names")
        found[name] = Definition(name, kind, text, tuple(sorted(set(uses))))
    for definition in found.values():
        for used in definition.uses:
            if used == definition.name:
                raise DefinitionsError(f"definitions.{definition.name} uses itself")
            if used not in found:
                raise DefinitionsError(f"definitions.{definition.name}.uses names {used}, which is not a definition "
                                       f"of the file")
    return _in_order(found)


def _in_order(found: dict[str, Definition]) -> list[Definition]:
    ordered: list[Definition] = []
    done: set[str] = set()

    def visit(name: str, path: list[str]) -> None:
        if name in done:
            return
        if name in path:
            cycle = path[path.index(name):] + [name]
            raise DefinitionsError(f"definitions use each other in a circle: {' uses '.join(cycle)}")
        for used in found[name].uses:
            visit(used, path + [name])
        done.add(name)
        ordered.append(found[name])

    for name in sorted(found):
        visit(name, [])
    return ordered


def dependents(definitions: list[Definition], name: str) -> list[Definition]:
    """Every definition that uses *name*, directly or by another, in the order they are made."""
    users = {name}
    for definition in definitions:                  # in order, so what uses a user comes after it
        if users & set(definition.uses):
            users.add(definition.name)
    return [d for d in definitions if d.name in users and d.name != name]
