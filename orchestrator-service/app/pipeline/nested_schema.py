"""
app/pipeline/nested_schema.py
─────────────────────────────
``schema_shape: "nested"``: the schema is shown the file as it is written, before it is flattened and renamed.

    flat:    parse → root_key → env slice → flatten → variables_map → @secret → CUE (flat)   → sink
    nested:  parse → root_key → env slice → @secret → CUE (nested) → flatten → variables_map → sink

The one thing a flat schema gives that a nested one does not give for free is *which keys* are ``@secret()`` and
``@logger()``. A flat schema says it in the field's own name; a nested one only by where the field sits. ``marks``
reads that by walking the schema's text:

    database: password: string @secret()              → database.password
    database: {password: string @secret()}            → database.password
    #Database: {password: string @secret()}           → refused: the path is not written down
    users: [string]: password: string @secret()       → refused: a pattern names no one field

A secret needs a fixed path, so ``@secret()`` anywhere else is refused, never ignored: a field that was to be read
from the secret manager must not keep the file's own value. ``@logger()`` elsewhere only logs, so it is skipped.

``check_secret_paths`` then asks CUE itself, with the file's paths, where ``@secret`` ends up: a field can get it
through a reference (``replica: database``), which the text does not show.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.pipeline import readings, transformer

logger = logging.getLogger(__name__)

FLAT, NESTED = "flat", "nested"
SHAPES = (FLAT, NESTED)


def shape_problem(value: object) -> str:
    """Why *value* is not a schema_shape, or "" when it is (absent and "" are "flat")."""
    if value is None or value == "" or value in SHAPES:
        return ""
    return f"schema_shape {json.dumps(value, default=str)} is not a shape: use {' or '.join(SHAPES)}"


def is_nested_shape(rule_config: Optional[dict]) -> bool:
    return (rule_config or {}).get("schema_shape") == NESTED


class AnnotationError(ValueError):
    """An @secret() that cannot be given one key, or a schema whose annotations cannot be read. The file fails."""


@dataclass(frozen=True)
class Marks:
    """The annotated keys of a nested schema, as flattening names them."""
    secrets: dict[str, Optional[str]] = field(default_factory=dict)   # key → the secret manager's ref, or None
    loggers: frozenset[str] = frozenset()


# ── The file, as the schema sees it ───────────────────────────────────────────

def tree_of(parsed: Any, flat_data: dict[str, str], key_value: bool) -> Any:
    """The file as a tree: as it parsed; a KEY=VALUE file (*key_value*) nested by its dots. Raises ValueError when a
    key is both a value and the parent of others."""
    if not isinstance(parsed, (dict, list)):
        return transformer.unflatten(flat_data)
    if key_value and isinstance(parsed, dict):
        return transformer.as_nested(parsed)
    return parsed


def with_values(tree: Any, flat_data: dict[str, str], keys) -> Any:
    """*tree* with the values *flat_data* holds for *keys* (read, or masked, secrets) put where those keys are."""
    keys = [k for k in keys if k in flat_data]
    if not keys:
        return tree
    copy = json.loads(json.dumps(tree, default=str))
    for key in keys:
        found = transformer._locate(copy, key, create=False)
        if found is not None:
            found[0][found[1]] = flat_data[key]
    return copy


def renamed(names, variables_map: dict[str, str]) -> frozenset[str]:
    """*names* (keys of the file) as variables_map leaves them."""
    out = set(names)
    for new_key, src_key in (variables_map or {}).items():
        if src_key in out:
            out.remove(src_key)
            out.add(new_key)
    return frozenset(out)


# ── Reading the schema ────────────────────────────────────────────────────────

_TOKEN = re.compile(
    r"(?P<comment>//[^\n]*)"
    r"|(?P<nl>\n)"
    r"|(?P<space>[ \t\r]+)"
    r"|(?P<attr>@[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<string>#*[\"'])"
    r"|(?P<ident>_?#[A-Za-z0-9_$]+|[A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?P<number>[0-9][0-9A-Za-z_.]*)"
    r"|(?P<punct>\.\.\.|==|!=|<=|>=|=~|!~|&&|\|\||.)"
)


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    line: int
    args: str = ""     # an attribute's text between its parentheses


def _skip_string(text: str, i: int) -> int:
    """The index after the string literal that starts at *i* (at its first ``#`` or quote)."""
    hashes = 0
    while text[i + hashes] == "#":
        hashes += 1
    quote = text[i + hashes]
    if text.startswith(quote * 3, i + hashes):
        quote *= 3
    end, escape = quote + "#" * hashes, "\\" + "#" * hashes
    j = i + hashes + len(quote)
    while j < len(text):
        if text.startswith(escape, j):
            j += len(escape)
            j = _skip_parens(text, j) if j < len(text) and text[j] == "(" else j + 1    # \( … ) is an expression
            continue
        if text.startswith(end, j):
            return j + len(end)
        j += 1
    raise AnnotationError("the schema has a string that is never closed")


def _skip_parens(text: str, i: int) -> int:
    """The index after the parenthesis that closes the one at *i*."""
    depth, j = 0, i
    while j < len(text):
        match = _TOKEN.match(text, j)
        assert match is not None          # the last alternative takes any character
        if match.lastgroup == "string":
            j = _skip_string(text, j)
            continue
        if match.group() == "(":
            depth += 1
        elif match.group() == ")":
            depth -= 1
            if depth == 0:
                return match.end()
        j = match.end()
    raise AnnotationError("the schema has a parenthesis that is never closed")


def _tokens(text: str) -> list[_Token]:
    out: list[_Token] = []
    i, line = 0, 1
    while i < len(text):
        match = _TOKEN.match(text, i)
        assert match is not None
        kind, end, args = str(match.lastgroup), match.end(), ""
        if kind == "string":
            end = _skip_string(text, i)
        elif kind == "attr" and end < len(text) and text[end] == "(":
            close = _skip_parens(text, end)
            args, end = text[end + 1:close - 1], close
        value = text[i:end] if kind == "string" else match.group()
        if kind not in ("comment", "space"):
            out.append(_Token(kind, value, line, args))
        line += text.count("\n", i, end)
        i = end
    return out


def _unquote(literal: str) -> str:
    """A quoted label's text. Labels are plain strings, whose escapes are JSON's."""
    body = literal.strip("#")[1:-1]
    try:
        return json.loads(f'"{body}"')
    except ValueError:
        return body


@dataclass
class _Frame:
    """An open ``{``, ``[`` or ``(``: the path its fields are under, and why that path is not a fixed one."""
    closer: str
    path: tuple[str, ...]
    why: str = ""
    # For a struct: the declaration being read. None until one starts.
    decl: Optional["_Decl"] = None


@dataclass
class _Decl:
    path: Optional[tuple[str, ...]]      # None: not a field (an embedding, a condition, a let)
    why: str = ""
    has_struct: bool = False
    header: bool = False                 # an `if`/`for` whose body has not opened: commas belong to it


def _next(tokens: list[_Token], i: int) -> int:
    """The index of the next token from *i* that is not a newline."""
    while i < len(tokens) and tokens[i].kind == "nl":
        i += 1
    return i


def _closing(tokens: list[_Token], i: int) -> int:
    """The index of the bracket that closes the one at *i*, or -1."""
    opener = tokens[i].value
    closer = {"[": "]", "(": ")"}[opener]
    depth = 0
    for j in range(i, len(tokens)):
        if tokens[j].value == opener:
            depth += 1
        elif tokens[j].value == closer:
            depth -= 1
            if depth == 0:
                return j
    return -1


def _label(tokens: list[_Token], i: int) -> Optional[tuple[str, str, int]]:
    """(segment, why it is not a fixed name, index after its ":") when a label starts at *i*."""
    token = tokens[i]
    why = ""
    if token.kind in ("ident", "string"):
        name, j = token.value, i + 1
        if token.kind == "string":
            name = _unquote(name)
            if "\\(" in token.value:
                why = "is on a field with a computed name"
        elif name.startswith(("#", "_#")):
            why = f"is inside the definition {name}"
        elif name.startswith("_"):
            why = f"is in the hidden field {name}"
        if j + 1 < len(tokens) and tokens[j].value == "=" and token.kind == "ident":    # alias=field: …
            return _label(tokens, _next(tokens, j + 1))
    elif token.value in ("[", "("):
        end = _closing(tokens, i)
        if end < 0:
            return None
        name, j = "*", end + 1
        why = "is in a pattern constraint" if token.value == "[" else "is on a field with a computed name"
    else:
        return None
    while j < len(tokens) and tokens[j].value in ("?", "!"):
        j += 1
    if j < len(tokens) and tokens[j].value == ":":
        return name, why, _next(tokens, j + 1)
    return None


# What a line can end with for CUE to put a comma there.
_ENDS_A_LINE = (")", "]", "}", "?", "...")


def _walk(tokens: list[_Token], found) -> None:
    """Call ``found(attribute token, path or None, why it has no fixed path)`` for each attribute."""
    stack = [_Frame("", ())]
    previous: Optional[_Token] = None
    i = 0
    while i < len(tokens):
        token, frame = tokens[i], stack[-1]
        struct = frame.closer in ("", "}")

        if token.kind == "nl":
            if struct and frame.decl and not frame.decl.header and previous is not None and (
                    previous.kind in ("ident", "string", "number", "attr") or previous.value in _ENDS_A_LINE):
                frame.decl = None
            i += 1
            continue

        if struct and frame.decl is None and token.value not in ("}", ","):
            i = _start_decl(tokens, i, frame)
            previous = None
            continue

        previous = token
        if token.kind == "attr":
            decl = frame.decl if struct else None
            if decl is None or decl.path is None:
                found(token, None, frame.why or "is not on a field")
            elif decl.has_struct:
                found(token, None, f"is on the struct {'.'.join(decl.path)}, not on one value")
            else:
                found(token, decl.path, decl.why or frame.why)
        elif token.value == "{":
            decl = frame.decl if struct else None
            path, why = frame.path, frame.why
            if decl is not None:
                if decl.path is not None:
                    path = decl.path
                why = why or decl.why
                decl.has_struct = True
                if decl.header:
                    decl.header = False
            elif not struct:
                owner = next((f for f in reversed(stack) if f.closer in ("", "}")), stack[0])
                if owner.decl is not None:
                    owner.decl.has_struct = True
                    path = owner.decl.path if owner.decl.path is not None else path
                    why = why or owner.decl.why
            stack.append(_Frame("}", path, why))
            previous = None
        elif token.value == "[":
            stack.append(_Frame("]", frame.path, frame.why or "is in a list element"))
        elif token.value == "(":
            stack.append(_Frame(")", frame.path, frame.why))
        elif token.value in ("}", "]", ")"):
            if token.value != frame.closer:
                raise AnnotationError(f"the schema's brackets do not match at line {token.line}")
            stack.pop()
        elif token.value == "," and struct and frame.decl is not None and not frame.decl.header:
            frame.decl = None
        i += 1
    if len(stack) != 1:
        raise AnnotationError("the schema has a bracket that is never closed")


def _start_decl(tokens: list[_Token], i: int, frame: _Frame) -> int:
    """Begin the declaration at *i* in *frame*; the index its value (or expression) starts at."""
    token = tokens[i]
    label = _label(tokens, i)
    if label is not None:
        path, why = frame.path, frame.why
        while label is not None:
            name, label_why, i = label
            path, why = (*path, name), why or label_why
            label = _label(tokens, i) if i < len(tokens) else None
        frame.decl = _Decl(path, why)
        return i
    if token.kind == "ident" and token.value in ("if", "for"):
        frame.decl = _Decl(None, "is inside a condition or a loop", header=True)
    elif token.kind == "ident" and token.value == "let":
        frame.decl = _Decl(None, "is inside a let")
    elif token.kind == "ident" and token.value in ("package", "import") and not frame.path:
        j = _next(tokens, i + 1)
        if j < len(tokens) and tokens[j].value == "(":
            return max(_closing(tokens, j) + 1, j + 1)
        while j < len(tokens) and tokens[j].kind != "nl":
            j += 1
        return j
    elif token.kind == "attr":
        frame.decl = _Decl(None)
        return i
    else:
        frame.decl = _Decl(None)
        return i
    return i + 1


_SECRET_ARGS = re.compile(r'^\s*(?:ref\s*=\s*"([^"]+)")?\s*$')

_FIX = ("a secret needs a fixed path: write it on a field spelled out from the top of the schema, for example "
        "`database: password: _ @secret()`")


def marks(text: str, name: str) -> Marks:
    """The annotated keys of the nested schema *text* (its file is *name*, for messages)."""
    if "@secret" not in text and "@logger" not in text:
        return Marks()
    secrets: dict[str, Optional[str]] = {}
    loggers: set[str] = set()

    def found(token: _Token, path: Optional[tuple[str, ...]], why: str) -> None:
        if token.value == "@logger":
            if path is not None and not why:
                loggers.add(".".join(path))
            else:
                logger.warning("%s:%d: @logger() %s; it logs nothing", name, token.line, why)
            return
        if token.value != "@secret":
            return
        where = f"{name}:{token.line}: @secret()"
        if path is None or why:
            raise AnnotationError(f"{where} {why}; {_FIX}")
        args = _SECRET_ARGS.match(token.args)
        if args is None:
            raise AnnotationError(f'{where}: ({token.args}) is not understood: use @secret() or @secret(ref="name")')
        key, ref = ".".join(path), args.group(1)
        if key in secrets and secrets[key] != ref:
            if secrets[key] is not None and ref is not None:
                raise AnnotationError(f"{where} names two secret managers for {key}: {secrets[key]} and {ref}")
            ref = ref or secrets[key]
        secrets[key] = ref

    _walk(_tokens(text), found)
    return Marks(secrets, frozenset(loggers))


def read_marks(schema_path: Path) -> Marks:
    """``marks`` of the schema at *schema_path*."""
    try:
        text = schema_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise AnnotationError(f"cannot read schema {schema_path.name}: {exc}") from exc
    return marks(text, schema_path.name)


# ── What CUE says is secret ───────────────────────────────────────────────────

def _skeleton(tree: Any) -> str:
    """*tree* as CUE with every value left open (``_``): the file's paths, and none of its values."""
    if isinstance(tree, dict):
        return "{%s}" % ", ".join(f"{readings.cue_string(str(k))}: {_skeleton(v)}" for k, v in tree.items())
    if isinstance(tree, (list, tuple)):
        return "[%s]" % ", ".join(_skeleton(v) for v in tree)
    return "_"


def check_values(tree: Any, secrets: dict[str, Optional[str]]) -> None:
    """A @secret() key holds one value: a section there would be passed over, and its file values kept."""
    for key in secrets:
        found = transformer._locate(tree, key, create=False)
        if found is not None and isinstance(found[0][found[1]], (dict, list)):
            raise AnnotationError(f"{key} is a @secret field, but this file has a section or a list there")


def check_secret_paths(cue: str, schema_path: Path, tree: Any, secrets: dict[str, Optional[str]],
                       timeout: float) -> None:
    """Refuse the file when CUE puts @secret on one of its paths that ``marks`` did not: a field that takes it
    from a reference or a pattern would otherwise keep the file's own value."""
    body = _skeleton(tree)
    with tempfile.TemporaryDirectory(prefix="vt_cue_") as tmp:
        skeleton = Path(tmp) / "skeleton.cue"
        skeleton.write_text(body[1:-1] + "\n" if isinstance(tree, dict) else body + "\n", encoding="utf-8")
        try:
            result = subprocess.run(
                [cue, "eval", "--all", "--show-attributes", str(schema_path), str(skeleton)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise AnnotationError(f"cannot tell which fields are @secret: cue eval timed out after {timeout}s") from exc
    if result.returncode != 0:
        error = (result.stderr or result.stdout or "unknown CUE error").strip()
        raise AnnotationError(f"cannot tell which of this file's fields are @secret: {error}")

    def found(token: _Token, path: Optional[tuple[str, ...]], why: str) -> None:
        if token.value != "@secret" or path is None or why:
            return                       # a definition or a pattern CUE kept: not one of the file's fields
        key = ".".join(path)
        if key not in secrets and transformer._locate(tree, key, create=False) is not None:
            raise AnnotationError(
                f"{schema_path.name}: {key} is @secret() through a reference or a pattern; "
                f"write `@secret()` on {key} itself")

    _walk(_tokens(result.stdout), found)
