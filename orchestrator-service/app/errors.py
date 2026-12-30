"""
app/errors.py
─────────────
What a person is told about an error, and what only the operator reads.

An exception's text can carry a host, an IP address, a user name, a path on the orchestrator's disk, a command line, the
topology of a cluster, or the values of a row. It belongs in the log, and in the trace when there is one. A person, who may
read it on a page, in a task's message or from ``vt``, is told what failed, and an id that leads to the rest.

    errors.public(exc, doing="read the history of staging", store="PostgreSQL")

returns the sentence, and logs the full text, with the traceback, under the id. Three kinds of error:

* varTrack's own text (a ``DependencyError``, an invalid tenant, a refused repository, a bad grant, a file that is not
  a schema file): shown, with passwords and the orchestrator's own paths hidden. Nothing is hidden, so it has no id.
* a store, the network or the disk failing: a fixed sentence about the kind ("can't connect to PostgreSQL"), and an id.
* the database's answer to a statement (a table that already exists): shown, as the database's message and its SQLSTATE
  without its DETAIL, HINT and CONTEXT lines, which can hold the values of a row.

Anything else is "failed", and an id.

The id is the trace id when a span is current (OTEL_ENABLED), so that the operator opens the trace that holds the
exception; else eight hex characters. Either is a field of the log line (``error_id``).
"""
from __future__ import annotations

import logging
import re
import secrets
import socket
import ssl
from contextlib import nullcontext
from typing import Any

from app import dependencies

logger = logging.getLogger(__name__)

# A line the database adds to its message, and the lines indented under it. They can hold a row's values.
_EXTRA = re.compile(r"^[ \t]*(DETAIL|HINT|CONTEXT|STATEMENT|LOCATION|QUERY):.*(?:\n[ \t]+.*)*\n?", re.M)

# MongoDB's duplicate key error quotes the value: E11000 duplicate key error collection: db.c index: i dup key: { email: "a@b" }
_DUP_KEY = re.compile(r"\s*dup key:.*$", re.S)

_SENTENCES = {
    "unreachable": "can't connect to {store}",
    "timeout": "{store} did not answer in time",
    "credentials": "{store} refused varTrack's credentials",
    "denied": "{store} did not allow it",
    "tls": "the TLS connection to {store} failed",
}

# (top-level module, class name) of a driver's error, by what it says. Matched without importing the driver.
_BY_CLASS: dict[tuple[str, str], str] = {
    ("pymongo", "ServerSelectionTimeoutError"): "unreachable",
    ("pymongo", "AutoReconnect"): "unreachable",
    ("pymongo", "ConnectionFailure"): "unreachable",
    ("pymongo", "NetworkTimeout"): "timeout",
    ("pymongo", "ExecutionTimeout"): "timeout",
    ("pymongo", "WTimeoutError"): "timeout",
    ("redis", "ConnectionError"): "unreachable",
    ("redis", "BusyLoadingError"): "unreachable",
    ("redis", "TimeoutError"): "timeout",
    ("redis", "AuthenticationError"): "credentials",
    ("redis", "NoPermissionError"): "denied",
    ("botocore", "EndpointConnectionError"): "unreachable",
    ("botocore", "ConnectTimeoutError"): "timeout",
    ("botocore", "ReadTimeoutError"): "timeout",
    ("botocore", "SSLError"): "tls",
    ("kazoo", "ConnectionLoss"): "unreachable",
    ("kazoo", "SessionExpiredError"): "unreachable",
    ("kazoo", "AuthFailedError"): "credentials",
    ("kazoo", "NoAuthError"): "denied",
    ("paramiko", "NoValidConnectionsError"): "unreachable",
    ("paramiko", "AuthenticationException"): "credentials",
    ("hvac", "VaultDown"): "unreachable",
    ("hvac", "Unauthorized"): "credentials",
    ("hvac", "Forbidden"): "denied",
    ("requests", "ConnectionError"): "unreachable",
    ("requests", "Timeout"): "timeout",
    ("requests", "SSLError"): "tls",
    ("urllib3", "NewConnectionError"): "unreachable",
    ("urllib3", "SSLError"): "tls",
    ("git", "GitCommandNotFound"): "unreachable",
}
# S3 and other AWS error codes (botocore ClientError).
_BY_CODE = {
    "AccessDenied": "denied", "AllAccessDisabled": "denied",
    "InvalidAccessKeyId": "credentials", "SignatureDoesNotMatch": "credentials", "ExpiredToken": "credentials",
}
# SQLSTATE: class 08 is a connection, 28 an authorization, 42501 a privilege; 22, 23, 42 (else), 0A and 2B are about the
# statement. MySQL's errnos for the same.
_MYSQL_UNREACHABLE = {2002, 2003, 2006, 2013}
_MYSQL_CREDENTIALS = {1045}
_MYSQL_DENIED = {1044, 1142, 1143, 1227}
_STATEMENT_SQLSTATE = ("22", "23", "42", "0A", "2B", "44")
_STATEMENT_CLASSES = {("psycopg", "ProgrammingError"), ("psycopg", "IntegrityError"), ("psycopg", "DataError"),
                      ("psycopg", "NotSupportedError"), ("pymysql", "ProgrammingError"), ("pymysql", "IntegrityError"),
                      ("pymysql", "DataError"), ("pymysql", "NotSupportedError")}


class StoreAnswer(RuntimeError):
    """The store's own answer to a command varTrack ran for the user's file (Redis refusing a write because the key holds
    another type): a person is shown it as it is."""


def _classes(exc: BaseException) -> set[tuple[str, str]]:
    return {(c.__module__.split(".")[0], c.__name__) for c in type(exc).__mro__}


def _sqlstate(exc: BaseException) -> str:
    state = getattr(exc, "sqlstate", None) or getattr(getattr(exc, "diag", None), "sqlstate", None)
    return state if isinstance(state, str) else ""


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def kind_of(exc: BaseException) -> str:
    """"unreachable", "timeout", "credentials", "denied", "tls", "statement", or "" for an error that is none of them."""
    state = _sqlstate(exc)
    if state:
        if state.startswith("08"):
            return "unreachable"
        if state.startswith("28"):
            return "credentials"
        if state == "42501":
            return "denied"
        if state == "57014":
            return "timeout"
        if state.startswith(_STATEMENT_SQLSTATE):
            return "statement"
    classes = _classes(exc)
    # A TLS failure is also an OSError: ask for it first.
    if isinstance(exc, ssl.SSLError):
        return "tls"
    for key in classes:
        if (found := _BY_CLASS.get(key)) == "timeout":
            return found
    errno = _int(exc.args[0]) if getattr(exc, "args", None) and ("pymysql", "OperationalError") in classes else None
    if errno is not None:
        if errno in _MYSQL_UNREACHABLE:
            return "unreachable"
        if errno in _MYSQL_CREDENTIALS:
            return "credentials"
        if errno in _MYSQL_DENIED:
            return "denied"
        # 1000-1999 are the server's answers to a statement (a duplicate column); 2000 and up are the client's, about the
        # connection.
        return "statement" if 1000 <= errno < 2000 else "unreachable"
    for key in classes:
        if key in _BY_CLASS:
            return _BY_CLASS[key]
    code = _int(getattr(exc, "code", None))
    if ("pymongo", "OperationFailure") in classes and code is not None:
        return "credentials" if code == 18 else "denied" if code == 13 else "statement"
    status = _int(getattr(exc, "status", None))
    if ("kubernetes", "ApiException") in classes and status is not None:
        return "credentials" if status == 401 else "denied" if status == 403 else ""
    if ("botocore", "ClientError") in classes:
        found = _BY_CODE.get(str(((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code") or ""))
        if found:
            return found
    if classes & _STATEMENT_CLASSES:
        return "statement"
    if ("psycopg", "OperationalError") in classes or ("pymysql", "OperationalError") in classes:
        return "unreachable"
    if isinstance(exc, (socket.gaierror, ConnectionError)):
        return "unreachable"
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return ""


def shown(exc: BaseException) -> bool:
    """Whether the exception's text is varTrack's own, about the request or the user's files: it can be told as it is."""
    from app import tenants
    from app.api import tokens
    from app.pipeline import repo_scope
    from app.pipeline.sinks import mongo_schema, sql_schema

    # SqlSyncError, SqlBusy and SchemaSyncError are raised by the sinks with text they built: their own, or a statement's
    # answer already cleaned by errors.public / errors.primary.
    if isinstance(exc, (StoreAnswer, dependencies.DependencyError, tenants.InvalidTenant, repo_scope.RepositoryNotAllowed,
                        tokens.GrantError, sql_schema.SchemaFileError, mongo_schema.SchemaFileError,
                        sql_schema.SqlSyncError, sql_schema.SqlBusy, mongo_schema.SchemaSyncError)):
        return True
    # A ValueError is how the sinks and the rules say "this file or this setting cannot be used": their own sentence.
    # No driver wraps its error in one.
    return isinstance(exc, ValueError) and (type(exc) is ValueError or type(exc).__module__.startswith("app."))


def statement_text(text: str) -> tuple[str, bool]:
    """A database's message without its DETAIL, HINT and CONTEXT lines, and whether any was there."""
    cleaned = _DUP_KEY.sub(" dup key: {...}", _EXTRA.sub("", text)).strip()
    return cleaned, cleaned != text.strip()


def primary(exc: BaseException) -> str:
    """The first line of a database's message about a statement, without what quotes a row, and without its secrets."""
    text, _ = statement_text(_message(exc))
    return dependencies.scrub(text.splitlines()[0] if text else "the statement failed")


def _trace_id() -> str:
    try:
        from opentelemetry import trace
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            return format(context.trace_id, "032x")
    except Exception:
        pass
    return ""


def _record_on_span(exc: BaseException, error_id: str, kind: str) -> None:
    try:
        from opentelemetry import trace
        span = trace.get_current_span()
        if span.get_span_context().is_valid and span.is_recording():
            span.set_attribute("vartrack.error_id", error_id)
            span.set_attribute("vartrack.error_kind", kind or "other")
            span.record_exception(exc)
    except Exception:
        pass


def _bound(**fields: Any):
    """The fields on every log line written inside the block (structlog's context), when structlog is installed."""
    try:
        import structlog
        return structlog.contextvars.bound_contextvars(**fields)
    except Exception:
        return nullcontext()


def public(exc: BaseException, *, doing: str, store: str = "") -> str:
    """What a person is told about *exc*, which happened while *doing* (``read the history of staging``) against *store*
    (``PostgreSQL``). The full text and the traceback are logged under an id; the id ends the answer."""
    if shown(exc):
        return dependencies.scrub(exc.reason if isinstance(exc, dependencies.DependencyError) else exc)

    kind = kind_of(exc)
    error_id = _trace_id() or secrets.token_hex(4)
    hidden = True
    own = getattr(exc, "told", None)
    if isinstance(own, str) and own:
        # An error that says, for a person, what it means (a refused push: "the branch is protected"); what the
        # other side printed stays in the log.
        told = dependencies.scrub(own)
        hidden = own != str(exc)
    elif kind == "statement":
        text, hidden = statement_text(_message(exc))
        state = _sqlstate(exc)
        told = dependencies.scrub(text.splitlines()[0] if text else "the statement failed")
        if state and f"({state})" not in told:
            told += f" ({state})"
    elif kind:
        told = _SENTENCES[kind].format(store=store or "the store")
    else:
        told = f"{doing} failed"
    _record_on_span(exc, error_id, kind)
    with _bound(error_id=error_id, error_kind=kind or "other", store=store):
        logger.warning("%s failed: %s", doing, dependencies.scrub(exc), exc_info=exc)
    return f"{told} (error {error_id})" if hidden else told


def sentence(exc: BaseException, *, doing: str, store: str = "") -> str:
    """Like ``public``, for a page that only reads: nothing of the exception's text is in the answer, not even a
    database's message about a statement. The sentence is chosen by the kind of error, and ends with the id."""
    kind = kind_of(exc)
    error_id = _trace_id() or secrets.token_hex(4)
    told = _SENTENCES[kind].format(store=store or "the store") if kind in _SENTENCES else f"{doing} failed"
    _record_on_span(exc, error_id, kind)
    with _bound(error_id=error_id, error_kind=kind or "other", store=store):
        logger.warning("%s failed: %s", doing, dependencies.scrub(exc), exc_info=exc)
    return f"{told} (error {error_id})"


def _message(exc: BaseException) -> str:
    """The text of the database's error. pymysql's is a pair, (errno, message)."""
    args: tuple[Any, ...] = getattr(exc, "args", ())
    if len(args) == 2 and isinstance(args[0], int) and isinstance(args[1], str):
        return args[1]
    return str(exc)
