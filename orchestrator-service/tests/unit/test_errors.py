"""What a person is told about an error (app/errors.py): the kind, never the host; the id; the log."""
from __future__ import annotations

import logging
import re
import socket
import ssl

import pytest

from app import dependencies, errors


def _driver(module: str, name: str, base=Exception, **attrs):
    """A class that looks, to app.errors, like *name* of *module*: no driver is imported."""
    return type(name, (base,), {"__module__": module, **attrs})


HOST = "db.internal"
IP = "10.0.4.7"


@pytest.fixture(autouse=True)
def _no_span(monkeypatch):
    monkeypatch.setattr(errors, "_trace_id", lambda: "")


def _told(exc, **kw):
    return errors.public(exc, doing="read the history of staging", store=kw.pop("store", "PostgreSQL"))


CASES = [
    # (the exception, the kind, what must be in the answer)
    (_driver("psycopg.errors", "OperationalError")(f'connection to server at "{HOST}" ({IP}), port 5432 failed: FATAL: '
                                                    'password authentication failed for user "vartrack"'),
     "unreachable", "can't connect to PostgreSQL"),
    (_driver("pymongo.errors", "ServerSelectionTimeoutError")(
        f"{HOST}:27017: timed out, Timeout: 30s, Topology Description: <TopologyDescription id: x, servers: "
        f"[<ServerDescription ('{HOST}', 27017) server_type: Unknown>]>"), "unreachable", "can't connect to PostgreSQL"),
    (_driver("redis.exceptions", "ConnectionError")(f"Error 10061 connecting to {HOST}:6379."), "unreachable",
     "can't connect to PostgreSQL"),
    (_driver("botocore.exceptions", "EndpointConnectionError")(f'Could not connect to the endpoint URL: "http://{HOST}:9000/"'),
     "unreachable", "can't connect to PostgreSQL"),
    (_driver("kazoo.exceptions", "ConnectionLoss")(f"{HOST}:2181"), "unreachable", "can't connect to PostgreSQL"),
    (ConnectionRefusedError(f"[Errno 111] Connection refused {IP}"), "unreachable", "can't connect to PostgreSQL"),
    (socket.gaierror(-2, f"Name or service not known {HOST}"), "unreachable", "can't connect to PostgreSQL"),
    (TimeoutError(f"timed out waiting for {HOST}"), "timeout", "PostgreSQL did not answer in time"),
    (_driver("pymongo.errors", "NetworkTimeout", _driver("pymongo.errors", "AutoReconnect"))(f"{HOST}:27017: timed out"),
     "timeout", "PostgreSQL did not answer in time"),
    (_driver("redis.exceptions", "TimeoutError")(f"Timeout reading from {HOST}:6379"), "timeout",
     "PostgreSQL did not answer in time"),
    (_driver("psycopg.errors", "InvalidPassword", Exception, sqlstate="28P01")(f'password authentication failed for user "vartrack" at {HOST}'),
     "credentials", "PostgreSQL refused varTrack's credentials"),
    (_driver("pymongo.errors", "OperationFailure", Exception, code=18)(f"Authentication failed. {HOST}"), "credentials",
     "PostgreSQL refused varTrack's credentials"),
    (_driver("paramiko.ssh_exception", "AuthenticationException")(f"Authentication failed for vartrack@{HOST}"),
     "credentials", "PostgreSQL refused varTrack's credentials"),
    (_driver("hvac.exceptions", "Unauthorized")(f"permission denied at {HOST}"), "credentials",
     "PostgreSQL refused varTrack's credentials"),
    (_driver("psycopg.errors", "InsufficientPrivilege", Exception, sqlstate="42501")('permission denied for table users of "vartrack"'),
     "denied", "PostgreSQL did not allow it"),
    (_driver("pymongo.errors", "OperationFailure", Exception, code=13)(f"not authorized on shop to execute command at {HOST}"),
     "denied", "PostgreSQL did not allow it"),
    (_driver("kubernetes.client.exceptions", "ApiException", Exception, status=403)(f"Forbidden {HOST}"), "denied",
     "PostgreSQL did not allow it"),
    (ssl.SSLError(1, f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed for {HOST}"), "tls",
     "the TLS connection to PostgreSQL failed"),
]


@pytest.mark.parametrize("exc,kind,sentence", CASES, ids=[f"{k}-{type(e).__name__}-{i}" for i, (e, k, _) in enumerate(CASES)])
def test_a_failing_store_is_told_by_its_kind_and_never_by_its_host(exc, kind, sentence, caplog):
    with caplog.at_level(logging.WARNING, logger="app.errors"):
        told = _told(exc)
    assert errors.kind_of(exc) == kind
    assert told.startswith(sentence + " (error ") and told.endswith(")")
    for leak in (HOST, IP, "vartrack", "27017", "6379", "9000", "TopologyDescription", "Errno"):
        assert leak not in told
    # the operator has all of it, under the same id
    error_id = told.rsplit("error ", 1)[1].rstrip(")")
    assert any(HOST in r.getMessage() or IP in r.getMessage() or "vartrack" in r.getMessage()
               or "Errno" in r.getMessage() or "6379" in r.getMessage() or "27017" in r.getMessage() or "9000" in r.getMessage()
               or "2181" in r.getMessage() for r in caplog.records)
    assert all(r.exc_info for r in caplog.records)
    assert error_id


def test_an_error_nothing_names_is_told_as_failed_with_an_id(caplog):
    with caplog.at_level(logging.WARNING, logger="app.errors"):
        told = errors.public(RuntimeError(f"boom at {HOST}"), doing="sync")
    assert told.startswith("sync failed (error ") and HOST not in told
    assert any(HOST in r.getMessage() for r in caplog.records)


def test_the_databases_answer_to_a_statement_is_shown_without_its_detail(caplog):
    class Duplicate(_driver("psycopg.errors", "UniqueViolation", _driver("psycopg", "IntegrityError"), sqlstate="23505")):
        pass

    exc = Duplicate('duplicate key value violates unique constraint "users_email_key"\n'
                    "DETAIL:  Key (email)=(alice@example.com) already exists.\n"
                    "CONTEXT:  SQL statement \"INSERT ...\"")
    with caplog.at_level(logging.WARNING, logger="app.errors"):
        told = _told(exc)
    assert told.startswith('duplicate key value violates unique constraint "users_email_key" (23505) (error ')
    assert "alice" not in told and "DETAIL" not in told and "CONTEXT" not in told
    assert any("alice@example.com" in r.getMessage() for r in caplog.records)


def test_a_statement_error_with_nothing_to_hide_carries_no_id():
    exc = _driver("psycopg.errors", "DuplicateTable", _driver("psycopg", "ProgrammingError"), sqlstate="42P07")(
        'relation "users" already exists')
    assert _told(exc) == 'relation "users" already exists (42P07)'


class _Own(dependencies.DependencyError):
    dependency = "git"


def test_varTracks_own_text_is_shown_after_scrub_and_has_no_id():
    exc = _Own("cannot read http://u:secret@git/x.git at main")
    assert errors.public(exc, doing="sync") == "cannot read http://u:***@git/x.git at main"


def test_the_id_is_the_trace_id_when_a_span_is_current(monkeypatch):
    monkeypatch.setattr(errors, "_trace_id", lambda: "0af7651916cd43dd8448eb211c80319c")
    recorded = {}
    monkeypatch.setattr(errors, "_record_on_span", lambda exc, i, k: recorded.update(id=i, kind=k))
    told = _told(TimeoutError("x"))
    assert told.endswith("(error 0af7651916cd43dd8448eb211c80319c)")
    assert recorded == {"id": "0af7651916cd43dd8448eb211c80319c", "kind": "timeout"}


def test_without_a_span_the_id_is_eight_hex_characters():
    told = _told(TimeoutError("x"))
    ident = told.rsplit("error ", 1)[1].rstrip(")")
    assert len(ident) == 8 and int(ident, 16) >= 0


def test_the_error_is_recorded_on_the_current_span():
    pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("t").start_as_current_span("request") as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        errors._record_on_span(TimeoutError("db.internal"), trace_id, "timeout")
    (done,) = exporter.get_finished_spans()
    assert done.attributes["vartrack.error_id"] == trace_id and done.attributes["vartrack.error_kind"] == "timeout"
    assert [e.name for e in done.events] == ["exception"]
    assert trace  # the module is the real one


def test_the_log_line_has_the_id_the_kind_and_the_store_as_fields():
    structlog = pytest.importorskip("structlog")
    seen = {}

    class Catch(logging.Handler):
        def emit(self, record):
            seen.update(structlog.contextvars.get_contextvars())

    handler = Catch()
    logging.getLogger("app.errors").addHandler(handler)
    try:
        told = _told(TimeoutError("x"))
    finally:
        logging.getLogger("app.errors").removeHandler(handler)
    assert seen["error_id"] == told.rsplit("error ", 1)[1].rstrip(")")
    assert seen["error_kind"] == "timeout" and seen["store"] == "PostgreSQL"
    assert "error_id" not in structlog.contextvars.get_contextvars()      # nothing is left bound afterwards


def test_scrub_hides_the_orchestrators_own_directories(monkeypatch, tmp_path):
    from app.config import settings
    monkeypatch.setattr(settings, "SCHEMA_CACHE_DIR", tmp_path / "schemas")
    dependencies._paths_regex.cache_clear()
    path = str(tmp_path / "schemas" / "demo" / "x")
    for form in (path, path.replace("\\", "/")):
        text = dependencies.scrub(f"clone into {form} failed")
        assert str(tmp_path).replace("\\", "/") not in text.replace("\\", "/") and "<cache>" in text
    dependencies._paths_regex.cache_clear()


def test_statement_text_drops_the_lines_that_can_hold_a_rows_values():
    text, hid = errors.statement_text("ERROR: bad\nDETAIL:  Key (a)=(1) exists.\n  more\nHINT:  try\nCONTEXT: x")
    assert text == "ERROR: bad" and hid
    assert errors.statement_text("plain") == ("plain", False)


# ── what a sync records (the sinks and the git writer) ─────────────────────────────────────────────────────────────────

def test_a_connection_the_sql_sink_could_not_make_does_not_name_its_host():
    from app.pipeline.sinks.sql_schema import SqlUnreachable

    exc = SqlUnreachable(f"cannot connect to database shop on {HOST}: OperationalError: connection refused {IP}")
    told = errors.public(exc, doing="sync db/x.yaml", store="postgres")
    assert told.startswith("can't connect to postgres (error ")
    assert HOST not in told and IP not in told


def test_a_sql_sync_error_keeps_the_text_the_sink_built():
    from app.pipeline.sinks.sql_schema import SqlBusy, SqlSyncError

    own = "applied 1 of 2, failed at 0002_add_phone: column already exists (42701)"
    assert errors.public(SqlSyncError(own), doing="sync") == own
    assert errors.public(SqlBusy("lock not available"), doing="sync") == "lock not available"


def test_a_mysql_error_is_a_statement_below_2000_and_a_connection_from_2000():
    operational = _driver("pymysql.err", "OperationalError")
    assert errors.kind_of(operational(1060, "Duplicate column name 'x'")) == "statement"
    assert errors.kind_of(operational(2003, f"Can't connect to MySQL server on '{HOST}'")) == "unreachable"
    assert errors.kind_of(operational(2055, "Lost connection")) == "unreachable"
    assert errors.kind_of(operational(1045, "Access denied for user 'vartrack'")) == "credentials"
    told = errors.public(operational(1060, "Duplicate column name 'x'"), doing="sync", store="mysql")
    assert told == "Duplicate column name 'x'"


def test_a_duplicate_key_does_not_quote_the_value():
    failure = _driver("pymongo.errors", "OperationFailure", Exception, code=11000)(
        'E11000 duplicate key error collection: shop.users index: email_1 dup key: { email: "alice@example.com" }')
    told = errors.public(failure, doing="sync", store="mongo")
    assert "alice" not in told and told.startswith("E11000 duplicate key error")


def test_a_refused_push_says_why_and_keeps_what_the_server_printed_in_the_log(caplog):
    from app.utils.git.publish import PublishError

    exc = PublishError("the branch is protected (main): remote: error at git.internal:3000 token ***",
                       told="the branch is protected (main)")
    with caplog.at_level(logging.WARNING, logger="app.errors"):
        told = errors.public(exc, doing="commit production", store="git")
    assert told.startswith("the branch is protected (main) (error ") and "git.internal" not in told
    assert "git.internal" in caplog.text


def test_a_permission_error_of_the_disk_is_a_denial():
    assert errors.kind_of(PermissionError(13, f"Permission denied: '/etc/{HOST}'")) == "denied"


def test_a_sinks_refusal_of_a_file_is_told_as_it_is():
    own = "app.yaml has secrets in it (password): the git sink does not store them"
    assert errors.public(ValueError(own), doing="write app.yaml", store="git") == own


def test_a_write_the_store_refused_is_told_with_the_stores_own_words():
    own = "Redis refused 1 of 2 commands of the write: WRONGTYPE Operation against a key holding the wrong kind of value"
    assert errors.public(errors.StoreAnswer(own), doing="write app.yaml", store="redis") == own


def test_a_reading_page_is_told_a_sentence_and_never_the_text_of_the_error():
    failure = _driver("psycopg.errors", "UndefinedTable", Exception, sqlstate="42P01")(
        'relation "users" does not exist\nDETAIL: Key (email)=(alice@example.com)')
    told = errors.sentence(failure, doing="read the history of live", store="postgres")
    assert re.fullmatch(r"read the history of live failed \(error [0-9a-f]{8}\)", told)
    refused = errors.sentence(_driver("psycopg.errors", "InvalidPassword", Exception, sqlstate="28P01")(f"user vartrack at {HOST}"),
                              doing="read", store="postgres")
    assert refused.startswith("postgres refused varTrack's credentials (error ") and HOST not in refused
