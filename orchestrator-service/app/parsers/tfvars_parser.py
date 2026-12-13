"""
app/parsers/tfvars_parser.py
─────────────────────────────
Parse Terraform variable definition files (.tfvars).

A .tfvars file is HCL syntax holding literal values only: Terraform allows no variable and no function in one. The values
come back as plain Python ones (a string without its quotes and with its escapes read, a number, a bool, None, a list, a
dict), so a sink that stores keys gets ``us-east-1`` and a sink that stores the file keeps each value's type.

A file that is not that (``region=us-east-1`` with no quotes, which Terraform refuses) is read as key=value lines, as
every .tfvars file was before.
"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# python-hcl2 writes a number with a minus sign as an expression: "${-2}".
_NEGATIVE = re.compile(r"^\$\{-(\d+(\.\d+)?([eE][+-]?\d+)?)\}$")
_HEREDOC = re.compile(r"^<<(-?)([A-Za-z_][\w-]*)\r?\n(.*?)(?:\r?\n)?[ \t]*\2$", re.DOTALL)
_ESCAPE = re.compile(r'\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.)|\$\$\{|%%\{|[$%]\{', re.DOTALL)
_SIMPLE = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


class NotLiteral(ValueError):
    """The file holds something a .tfvars file cannot: an expression, a reference, a block."""


def parse(content: str, file_path: str = "", strict: bool = False) -> Any:
    """The variables *content* sets. *strict* raises instead of reading a file that is not one as key=value lines."""
    try:
        import hcl2
        options = hcl2.SerializationOptions(with_comments=False)
        return {_name(k): _value(v) for k, v in hcl2.loads(content, serialization_options=options).items()}
    except Exception as exc:
        if strict:
            raise ValueError(f"does not parse as tfvars: {exc}") from exc
        logger.warning("%s is not Terraform variable syntax (%s) - reading it as key=value lines", file_path, exc)
    from app.parsers import kv_parser
    return kv_parser.parse(content, file_path)


def _name(key: str) -> str:
    return _string(key[1:-1]) if _quoted(key) else key


def _quoted(value: str) -> bool:
    return len(value) >= 2 and value[0] == '"' and value[-1] == '"'


def _value(value: Any) -> Any:
    if isinstance(value, dict):
        if "__is_block__" in value:
            raise NotLiteral("a .tfvars file has no blocks")
        return {_name(k): _value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_value(v) for v in value]
    if not isinstance(value, str):
        return value
    if _quoted(value):
        inner = value[1:-1]
        heredoc = _HEREDOC.match(inner)
        return _heredoc(heredoc) if heredoc else _string(inner)
    negative = _NEGATIVE.match(value)
    if negative:
        number = negative.group(1)
        return -float(number) if any(c in number for c in ".eE") else -int(number)
    raise NotLiteral(f"{value!r} is not a literal value")


def _string(inner: str) -> str:
    """The text of a quoted string, its escapes read. An unescaped ``${`` or ``%{`` is a template, which is not allowed."""
    def replace(match: "re.Match[str]") -> str:
        token = match.group(0)
        if token == "$${":
            return "${"
        if token == "%%{":
            return "%{"
        if token in ("${", "%{"):
            raise NotLiteral("a .tfvars string holds no template")
        code = match.group(1)
        if code[0] in "uU" and len(code) > 1:
            return chr(int(code[1:], 16))
        if code not in _SIMPLE:
            raise NotLiteral(f"\\{code} is not an escape")
        return _SIMPLE[code]

    return _ESCAPE.sub(replace, inner)


def _heredoc(match: "re.Match[str]") -> str:
    """A heredoc's lines, each ending in a newline; ``<<-`` takes off the indentation they share."""
    strip, body = match.group(1), match.group(3)
    lines = body.split("\n")
    if strip:
        widths = [len(line) - len(line.lstrip(" \t")) for line in lines if line.strip()]
        cut = min(widths, default=0)
        lines = [line[cut:] for line in lines]
    return "\n".join(lines) + "\n" if body else ""
