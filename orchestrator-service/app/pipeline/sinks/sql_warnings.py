"""
app/pipeline/sinks/sql_warnings.py
──────────────────────────────────
What a migration's statement does to the table it names, in the words of a dry run: it blocks writes, rewrites the table,
reads it all under a lock, or locks every row it changes. Recognised over the statement's words, outside strings, and
weighed by the table's row count in the database the sync changes. A warning never stops a sync: stopping is the schema's
job.
"""
from __future__ import annotations

import re
from typing import Optional

from app.pipeline.sinks import sql_text

DEFAULT_LARGE_TABLE_ROWS = 100_000

_NAME = r'((?:"[^"]+"|`[^`]+`|[A-Za-z_][\w$]*)(?:\.(?:"[^"]+"|`[^`]+`|[A-Za-z_][\w$]*))?)'
_INDEX = re.compile(r"^\s*create\s+(?:unique\s+)?index\s+(?!concurrently\b)(?:if\s+not\s+exists\s+)?(?:\S+\s+)?on\s+(?:only\s+)?"
                    + _NAME, re.IGNORECASE)
_ALTER = re.compile(r"^\s*alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?" + _NAME, re.IGNORECASE)
_UPDATE = re.compile(r"^\s*update\s+(?:only\s+)?" + _NAME, re.IGNORECASE)
_DELETE = re.compile(r"^\s*delete\s+from\s+(?:only\s+)?" + _NAME, re.IGNORECASE)
_TYPE = re.compile(r"\balter\s+(?:column\s+)?\S+\s+(?:set\s+data\s+)?type\b", re.IGNORECASE)
_NOT_NULL = re.compile(r"\bset\s+not\s+null\b", re.IGNORECASE)
_CONSTRAINT = re.compile(r"\badd\s+(?:constraint\s+\S+\s+)?(?:foreign\s+key|check)\b", re.IGNORECASE)
_NOT_VALID = re.compile(r"\bnot\s+valid\b", re.IGNORECASE)
_MODIFY = re.compile(r"\b(?:modify|change)\s+(?:column\s+)?", re.IGNORECASE)
_ALGORITHM = re.compile(r"\balgorithm\s*=?\s*(?:instant|inplace)\b", re.IGNORECASE)


def _masked(statement: str) -> str:
    """*statement* with what is inside quotes blanked, so a word in a string is not read as one. Same length."""
    def blank(match: re.Match) -> str:
        return match.group(0)[0] + "_" * (len(match.group(0)) - 2) + match.group(0)[-1]

    return re.sub(r"'(?:[^']|'')*'", blank, statement)


def _bare(name: str) -> str:
    return ".".join(part.strip('"`') for part in name.split("."))


def findings(sql: str, engine: str) -> list[tuple[str, str]]:
    """(table, what the statement does to it) for each statement of *sql* that locks or rewrites a table."""
    found: list[tuple[str, str]] = []
    for statement in sql_text.statements(sql, engine):
        text = _masked(statement)
        if (m := _INDEX.match(text)) and engine == "postgres":
            found.append((_bare(m.group(1)), "blocks writes to {t} while it builds"))
        elif m := _ALTER.match(text):
            table, rest = _bare(m.group(1)), text[m.end():]
            if engine == "postgres":
                if _TYPE.search(rest):
                    found.append((table, "rewrites {t}, blocking reads and writes"))
                if _NOT_NULL.search(rest) or (_CONSTRAINT.search(rest) and not _NOT_VALID.search(rest)):
                    found.append((table, "reads the whole of {t} under a lock"))
            elif _MODIFY.search(rest) and not _ALGORITHM.search(rest):
                found.append((table, "copies {t}: add ALGORITHM=INSTANT or INPLACE to make it fail instead"))
        elif m := (_UPDATE.match(text) or _DELETE.match(text)):
            found.append((_bare(m.group(1)),
                          "locks every row of {t} it changes until it ends: split it over several migrations"))
    return [(table, what.format(t=table)) for table, what in found]


def about(rows: int) -> str:
    if rows >= 1_000_000:
        return f"{rows / 1_000_000:.1f}".removesuffix(".0") + "M"
    if rows >= 1_000:
        return f"{rows / 1_000:.0f}K"
    return str(rows)


def warning(migration_id: str, table: str, what: str, rows: Optional[int]) -> str:
    return f"migration {migration_id} {what}: {table} has about {about(rows or 0)} rows here"
