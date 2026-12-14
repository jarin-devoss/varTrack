"""
app/pipeline/sinks/sql_text.py
──────────────────────────────
How many statements a migration holds, and how each begins. The SQL sink needs no more than that: MySQL commits every
schema statement on its own, so a migration holds one; and a migration that runs in Postgres's transaction must not
end it.

A semicolon inside a string, a quoted name, a comment or a dollar-quoted body ends nothing.
"""
from __future__ import annotations

import re

_DOLLAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def statements(sql: str, engine: str) -> list[str]:
    """The statements of *sql*, comments left out; one that is only space or a comment is none."""
    mysql = engine == "mysql"
    out: list[str] = []
    current: list[str] = []
    i, end = 0, len(sql)

    def finish() -> None:
        text = "".join(current).strip()
        if text:
            out.append(text)
        current.clear()

    while i < end:
        char, pair = sql[i], sql[i:i + 2]
        if char in "'\"" or (mysql and char == "`"):
            # A backslash escapes in MySQL's strings, and in Postgres's only in E'…'.
            escapes = char != "`" and (mysql or (char == "'" and _is_e_string(sql, i)))
            stop = _end_of_quoted(sql, i, char, escapes)
            current.append(sql[i:stop])
            i = stop
        elif _line_comment(sql, i, mysql):
            newline = sql.find("\n", i)
            i = end if newline < 0 else newline
            current.append(" ")
        elif pair == "/*" and not (mysql and sql[i:i + 3] == "/*!"):       # MySQL runs what /*! … */ holds
            i = _end_of_comment(sql, i, nests=not mysql)
            current.append(" ")
        elif not mysql and char == "$" and (tag := _DOLLAR.match(sql, i)) and not _in_a_word(sql, i):
            close = sql.find(tag.group(), tag.end())
            stop = end if close < 0 else close + len(tag.group())
            current.append(sql[i:stop])
            i = stop
        elif char == ";":
            finish()
            i += 1
        else:
            current.append(char)
            i += 1
    finish()
    return out


def first_word(statement: str) -> str:
    match = re.match(r"\W*([A-Za-z_]+)", statement)
    return match.group(1).lower() if match else ""


def _in_a_word(sql: str, i: int) -> bool:
    return i > 0 and (sql[i - 1].isalnum() or sql[i - 1] in "_$")


def _is_e_string(sql: str, i: int) -> bool:
    return i > 0 and sql[i - 1] in "eE" and not _in_a_word(sql, i - 1)


def _end_of_quoted(sql: str, start: int, quote: str, escapes: bool) -> int:
    i = start + 1
    while i < len(sql):
        if escapes and sql[i] == "\\":
            i += 2
        elif sql[i] == quote:
            if sql[i + 1:i + 2] != quote:          # a doubled quote is the quote itself
                return i + 1
            i += 2
        else:
            i += 1
    return len(sql)


def _line_comment(sql: str, i: int, mysql: bool) -> bool:
    if mysql:
        # MySQL's "--" starts a comment only before a space: 1--1 is arithmetic.
        return sql[i] == "#" or (sql[i:i + 2] == "--" and (i + 2 >= len(sql) or sql[i + 2].isspace()))
    return sql[i:i + 2] == "--"


def _end_of_comment(sql: str, start: int, *, nests: bool) -> int:
    depth, i = 1, start + 2
    while i < len(sql):
        if sql[i:i + 2] == "*/":
            depth -= 1
            i += 2
            if not depth:
                return i
        elif nests and sql[i:i + 2] == "/*":
            depth += 1
            i += 2
        else:
            i += 1
    return len(sql)
