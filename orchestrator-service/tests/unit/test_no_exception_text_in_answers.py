"""No exception text reaches an answer unchecked.

An exception's text can carry a host, an IP address, a user name, a path or the values of a row. What a person reads (an
HTTP answer, a gRPC abort, a task's message or event, a file's result) is built by ``app.errors.public``, which keeps the
text in the log. This test walks the AST of the code that builds those answers and fails when the variable of an
``except ... as exc`` reaches one of them by name, in an f-string or through ``str()``.

A use is fine when it is wrapped in ``errors.public(...)`` or ``dependencies.scrub(...)``, or when it only asks what the
exception is (``type(exc)``, ``isinstance``). The few other places are listed in ``ALLOWED``, each with its reason.
"""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"

WALKED = ["api", "grpc_server", "ui/views.py", "ui/recorder.py", "tasks", "pipeline"]

# What a person reads: a call that builds an answer, or a keyword that names one.
ANSWER_CALLS = {"HTTPException", "abort", "task_errored", "fail", "PruneOutcome", "SyncResult", "Plan", "SqlSyncError",
                "SchemaSyncError", "SqlUnreachable", "SqlBusy", "PublishError", "DependencyError", "LockUnavailable"}
ANSWER_KEYWORDS = {"error", "reason", "message", "detail", "note"}
# Wrapping that makes the text fit to show, or that only asks what the exception is.
SAFE_CALLS = {"public", "sentence", "scrub", "type", "isinstance", "issubclass", "primary", "statement_text", "id", "repr_type"}
# Calls that only write to a log.
LOG_CALLS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}

# (path from app/, function) -> why the text may be shown. Everything here is varTrack's own words about the user's own
# files or request, never a store's or the network's.
_OWN_TENANT = "InvalidTenant: varTrack's own sentence about the tenant name the caller sent"
ALLOWED: dict[tuple[str, str], str] = {
    ("api/deps.py", "tenant_in_scope"): _OWN_TENANT,
    ("api/deps.py", "route_push"): "RepositoryNotAllowed: varTrack's own sentence about the repository the sender named",
    ("api/routers/ui.py", "_tenants"): _OWN_TENANT,
    ("api/routers/ui.py", "list_keys"): "views.key_entries raises the text errors.public already made",
    ("api/routers/webhooks.py", "schema_webhook"): _OWN_TENANT,
    ("grpc_server/cli_servicer.py", "_tenant_for"): _OWN_TENANT,
    ("grpc_server/cli_servicer.py", "ListTasks"): "ValueError of a bad cursor: varTrack's own sentence about the request",
    ("tasks/etl.py", "process_webhook_task"): "RepositoryNotAllowed and RepoConfigError: varTrack's own sentences about "
                                              "the repository and about the repository's vartrack.json",
    ("tasks/etl.py", "process_cli_sync_task"): "AmbiguousRule and the ValueError of a revision: varTrack's own sentences "
                                               "about the request",
    ("pipeline/sinks/mongo_schema.py", "_convert"): "the JSON error of the validator vartrack-bundle printed for the "
                                                    "user's own schema file",
    ("pipeline/sinks/mongo_schema.py", "_waiting"): "ValueError of the rule's `after`: varTrack's own sentence",
    ("pipeline/sinks/mongo_schema.py", "_write"): "_failure builds its text with errors.public",
    ("pipeline/sinks/sql.py", "_table"): "ValueError of the rule's table name: varTrack's own sentence",
    ("pipeline/sinks/sql_schema.py", "_for"): "ValueError of the rule's database name: varTrack's own sentence",
    ("pipeline/sinks/sql_schema.py", "_before"): "ValueError of the rule's `after`: varTrack's own sentence",
    ("pipeline/validator.py", "_named"): "ValueError of a schema path that leaves the schema directory: varTrack's own "
                                         "sentence",
}


def _files() -> list[Path]:
    out: list[Path] = []
    for entry in WALKED:
        path = APP / entry
        out += sorted(path.rglob("*.py")) if path.is_dir() else [path]
    return [p for p in out if "generated" not in p.parts]


def _name(func: ast.expr) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


class _Finder(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.found: list[tuple[str, int, str]] = []
        self._function = "<module>"

    def visit_FunctionDef(self, node):  # noqa: N802
        before, self._function = self._function, node.name
        self.generic_visit(node)
        self._function = before

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ExceptHandler(self, node):  # noqa: N802
        if node.name:
            for statement in node.body:
                self._scan(statement, node.name)
        self.generic_visit(node)

    def _uses(self, node: ast.AST, name: str) -> bool:
        """Whether *name* is used in *node* outside what makes it fit to show."""
        if isinstance(node, ast.Call) and _name(node.func) in SAFE_CALLS | LOG_CALLS:
            return False
        if isinstance(node, ast.Name):
            return node.id == name
        return any(self._uses(child, name) for child in ast.iter_child_nodes(node))

    def _report(self, node: ast.AST, name: str) -> None:
        self.found.append((self.path, node.lineno, self._function))

    def _scan(self, node: ast.AST, name: str) -> None:
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and _name(child.func) not in SAFE_CALLS | LOG_CALLS:
                if _name(child.func) in ANSWER_CALLS and any(
                        self._uses(arg, name) for arg in [*child.args, *(k.value for k in child.keywords)]):
                    self._report(child, name)
                else:
                    for keyword in child.keywords:
                        if keyword.arg in ANSWER_KEYWORDS and self._uses(keyword.value, name):
                            self._report(child, name)
            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    key = target.attr if isinstance(target, ast.Attribute) else (
                        target.slice.value if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                        else "")
                    if key in ANSWER_KEYWORDS and self._uses(child.value, name):
                        self._report(child, name)
            elif isinstance(child, ast.Return) and isinstance(child.value, ast.Dict):
                if any(v is not None and self._uses(v, name) for v in child.value.values):
                    self._report(child, name)


def _findings() -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for path in _files():
        finder = _Finder(path.relative_to(APP).as_posix())
        finder.visit(ast.parse(path.read_text(encoding="utf-8")))
        found += finder.found
    return found


def test_no_exception_text_reaches_an_answer_unchecked():
    unchecked = [f"{path}:{line} in {function}()" for path, line, function in _findings()
                 if (path, function) not in ALLOWED]
    assert not unchecked, (
        "the text of an exception reaches an answer; wrap it in errors.public(exc, doing=..., store=...) so that it "
        "stays in the log:\n  " + "\n  ".join(unchecked))


def test_every_allowed_place_is_still_needed():
    seen = {(path, function) for path, _line, function in _findings()}
    stale = [key for key in ALLOWED if key not in seen]
    assert not stale, f"these are no longer found, remove them from ALLOWED: {stale}"


def test_the_guard_catches_a_planted_use(tmp_path):
    source = (
        "def handler(x):\n"
        "    try:\n"
        "        x()\n"
        "    except Exception as exc:\n"
        "        raise HTTPException(status_code=502, detail=f'cannot read: {exc}')\n"
    )
    finder = _Finder("planted.py")
    finder.visit(ast.parse(source))
    assert finder.found == [("planted.py", 5, "handler")]

    fixed = source.replace("{exc}", "{errors.public(exc, doing=\"read\")}")
    finder = _Finder("planted.py")
    finder.visit(ast.parse(fixed))
    assert finder.found == []
