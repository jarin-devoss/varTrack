"""
tests/unit/test_nested_schema.py

``schema_shape: "nested"``: the schema is shown the file as it is written. What it accepts is what the flat form
accepts, @secret and @logger are found by where a field sits, and a @secret with no fixed path is refused.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

for _m in ("vartrack_core", "pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

from app.pipeline import nested_schema, readings
from app.pipeline.models import PayloadContext
from app.pipeline.rule_layers import refusal
from app.pipeline.stage_etl import run_stage_etl, run_stage_etl_content
from tests.unit.test_docs_schemas import CASES, check, needs_cue

COMMIT = "c0ffee" * 6


# ── which keys are @secret ───────────────────────────────────────────────────

@pytest.mark.parametrize("schema, secrets, loggers", [
    ('database: password: string @secret()\n', {"database.password": None}, set()),
    ('database?: {\n  host: string @logger()\n  password?: string @secret(ref="bla") // why\n}\n',
     {"database.password": "bla"}, {"database.host"}),
    ('cache: "a.b": token: string @secret() @logger()\n', {"cache.a.b.token": None}, {"cache.a.b.token"}),
    ('a: close({\n  p: string & !="" @secret()\n})\n', {"a.p": None}, set()),
    ('a: {x: "a" |\n  "b" @secret(), y: *1 | int @logger()}\n', {"a.x": None}, {"a.y"}),
    ('a: {p: string @secret()} | {q: string}\n', {"a.p": None}, set()),
    ('import "strings"\n\np: string & strings.MinRunes(1) @secret()\n', {"p": None}, set()),
    ('s: """\n  { : @secret()\n  """\nr: #"}{"# @secret()\n', {"r": None}, set()),
    ('#D: {host: string}\ndatabase: #D\ndatabase: password: _ @secret()\n', {"database.password": None}, set()),
    ('#D: {host: string @logger()}\nusers: [string]: name: string @logger()\n', {}, set()),
    ('a: b: int\n', {}, set()),
])
def test_the_annotated_keys_are_read_by_where_a_field_sits(schema, secrets, loggers):
    marks = nested_schema.marks(schema, "s.cue")
    assert (marks.secrets, set(marks.loggers)) == (secrets, loggers)


@pytest.mark.parametrize("schema, why", [
    ('#D: {p: string @secret()}\ndb: #D\n', "is inside the definition #D"),
    ('users: [string]: p: string @secret()\n', "is in a pattern constraint"),
    ('[=~"^db"]: {p: string @secret()}\n', "is in a pattern constraint"),
    ('l: [...{p: string @secret()}]\n', "is in a list element"),
    ('if a == 1 {\n  p: string @secret()\n}\n', "is inside a condition or a loop"),
    ('for k, v in x {\n  p: v @secret()\n}\n', "is inside a condition or a loop"),
    ('let y = {p: string @secret()}\n', "is inside a let"),
    ('_h: p: string @secret()\n', "is in the hidden field _h"),
    ('"\\(x)": string @secret()\n', "is on a field with a computed name"),
    ('@secret()\np: int\n', "is not on a field"),
    ('db: {p: string} @secret()\n', "is on the struct db"),
    ('p: string @secret(mount/path#key)\n', "is not understood"),
    ('p: string @secret(ref="a")\np: _ @secret(ref="b")\n', "names two secret managers"),
])
def test_a_secret_with_no_fixed_path_is_refused(schema, why):
    with pytest.raises(nested_schema.AnnotationError) as error:
        nested_schema.marks(schema, "s.cue")
    assert why in str(error.value) and "s.cue" in str(error.value)


def test_a_schema_with_no_annotations_is_not_walked():
    assert nested_schema.marks('a: "never closed\n', "s.cue") == nested_schema.Marks()


# ── the file the schema is shown ─────────────────────────────────────────────

def test_nested_data_says_which_key_each_line_is():
    text, keys = readings.nested_data_for_cue({"a": {"b.c": 1, "l": [{"x": "1"}, []]}, "e": {}, "n": None})
    lines = text.splitlines()
    by_key = {key: lines[number - 1] for number, key in keys.items()}
    assert by_key["a.b.c"] == '"b.c": *1 | "1"'
    assert by_key["a.l.0.x"] == '"x": *"1" | 1'
    assert by_key["e"] == '"e": {}'
    assert by_key["n"] == '"n": *null | ""'


def test_a_deeply_nested_file_does_not_overflow():
    tree: dict = {}
    node = tree
    for _ in range(5000):
        node["a"] = {}
        node = node["a"]
    readings.nested_data_for_cue(tree)


def _nested_check(schema: str, name: str, text: str, tmp: Path):
    """check() of test_docs_schemas, with the file shown as it is written."""
    return check(schema, name, text, tmp, nested=True)


_FLAT_LABEL = re.compile(r'^"([^"]+)"(\??):', re.MULTILINE)


def _nested(schema: str):
    """A flat schema written nested: "a.b.c"?: T as "a": "b": "c"?: T. None for one that uses patterns."""
    if re.search(r"^\s*\[", schema, re.MULTILINE):
        return None

    def label(m):
        return ": ".join(f'"{part}"' for part in m.group(1).split(".")) + m.group(2) + ":"

    return _FLAT_LABEL.sub(label, schema)


DOC_CASES = [(c[0], c[2], c[3], c[4], c[5]) for c in CASES if not c[7] and _nested(c[2]) is not None]


@needs_cue
@pytest.mark.parametrize("where, schema, name, text, fails", DOC_CASES, ids=[c[0] for c in DOC_CASES])
def test_the_docs_examples_pass_and_fail_alike_flat_and_nested(tmp_path, where, schema, name, text, fails):
    flat_error = check(schema, name, text, tmp_path)
    nested_error = _nested_check(_nested(schema), name, text, tmp_path)
    assert (flat_error is None) == (nested_error is None) == (not fails), f"{where}:\n{flat_error}\n{nested_error}"


def test_the_docs_examples_were_converted():
    assert len(DOC_CASES) >= 8


@needs_cue
def test_readings_hold_in_nested_data(tmp_path):
    schema = 'db: {port: int & >1024, zip: int}\n'
    assert _nested_check(schema.replace("zip: int", "zip: string"), "a.yaml",
                         'db:\n  port: "8080"\n  zip: "0123"\n', tmp_path) is None
    error = _nested_check(schema, "a.yaml", 'db:\n  port: 8080\n  zip: "0123"\n', tmp_path)
    assert 'db.zip = "0123" in a.yaml' in error


@needs_cue
def test_a_nested_error_names_the_path(tmp_path):
    schema = "collections: [string]: indexes: [string]: keys: [...{field: string, order: 1 | -1}]\n"
    error = _nested_check(schema, "db.yaml",
                          "collections:\n  users:\n    indexes:\n      phone_1:\n        keys:\n"
                          "          - {field: phone, order: 2}\n", tmp_path)
    assert 'collections.users.indexes.phone_1.keys.0.order = "2" in db.yaml' in error


@needs_cue
def test_a_definition_refuses_a_key_it_does_not_name(tmp_path):
    error = _nested_check("#D: {host: string}\ndatabase: #D\n", "a.yaml", "database: {host: h, hots: h}\n", tmp_path)
    assert "database.hots" in error and "not allowed" in error


@needs_cue
def test_a_key_value_file_is_nested_by_its_dots(tmp_path):
    assert _nested_check("database: {host: string, port: int}\n", "app.env",
                         "database.host=h\ndatabase.port=5432\n", tmp_path) is None
    with pytest.raises(ValueError, match="'log'"):
        _nested_check("log: _\n", "app.env", "log=on\nlog.level=info\n", tmp_path)


# ── the ETL ──────────────────────────────────────────────────────────────────

class _Schemas:
    def __init__(self, root):
        self.root = root

    def current_schema_root(self, tenant_id):
        return self.root

    def schema_commit(self, tenant_id):
        return COMMIT


def _context(rule, dry_run=False):
    return PayloadContext(platform="gitea", repo_url="https://git/acme/configs", ref="refs/heads/main",
                          branch="main", commit_sha="abc", tag=None, pr_number=None, dry_run=dry_run,
                          rule_config={"platform": "gitea", "datasource": "mongo", "root_key": "",
                                       "branch_as_env": True, "schema_shape": "nested",
                                       "strict_validation": True, **rule},
                          parsed_payload={})


def _etl(repo, content, rule=None, *, path="app.yaml", cli=False, dry_run=False, vault="from-vault-123"):
    asked: list[str] = []

    def fetch(sm_config, secret_path, key):
        asked.append(key)
        return vault

    with (patch("app.pipeline.stage_etl.collect_files", return_value=[(path, content)]),
          patch("app.schema_registry.manager.get_schema_manager", return_value=_Schemas(repo)),
          patch("app.pipeline.secret_resolver.effective_secrets", return_value={"default": {"path_prefix": "p"}}),
          patch("app.pipeline.secret_resolver._fetch_from_sm", side_effect=fetch)):
        if cli:
            result = run_stage_etl_content(_context(rule or {}, dry_run), path, content, "yaml", "main", "acme")
        else:
            result = run_stage_etl(_context(rule or {}, dry_run), datasource="mongo", tenant_id="acme")
    return result, asked


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "app.yaml.cue").write_text(
        'import "strings"\n\n'
        '#Database: {host: string, password: string, port?: int}\n'
        'database: #Database\n'
        'database: password: strings.MinRunes(8) @secret() @logger()\n', encoding="utf-8")
    return tmp_path


FILE = "database:\n  host: h\n  password: x\n  port: 5432\n"


@needs_cue
@pytest.mark.parametrize("cli", [False, True], ids=["webhook", "vt sync"])
def test_a_secret_is_read_checked_and_renamed_after_the_check(repo, cli):
    rule = {"variables_map": {"DB_PASSWORD": "database.password"}}
    etl, asked = _etl(repo, FILE, rule, cli=cli)
    assert etl.errors == [], etl.error_reasons
    [f] = etl.files
    assert asked == ["database.password"]            # the vault key is the file's own name, not the renamed one
    assert f.validation == "ok"                      # "x" is too short: the schema saw the secret, not the file
    assert f.flat_data == {"DB_PASSWORD": "from-vault-123", "database.host": "h", "database.port": "5432"}
    assert f.secret_fields == frozenset({"DB_PASSWORD"}) and f.logger_fields == frozenset({"DB_PASSWORD"})
    assert f.data["DB_PASSWORD"] == "from-vault-123" and "password" not in f.data["database"]


@needs_cue
def test_a_secret_is_masked_on_a_dry_run(repo):
    (repo / "app.yaml.cue").write_text("database: password: string @secret()\n", encoding="utf-8")
    etl, _ = _etl(repo, FILE, dry_run=True)
    assert etl.files[0].flat_data["database.password"] == "***"
    assert etl.files[0].data["database"]["password"] == "***"


@needs_cue
def test_a_secret_in_a_definition_fails_the_file_and_nothing_is_written(repo):
    (repo / "app.yaml.cue").write_text("#D: {password: string @secret()}\ndatabase: #D\n", encoding="utf-8")
    etl, asked = _etl(repo, FILE, {"strict_validation": False})
    assert etl.files == [] and asked == []
    assert "is inside the definition #D" in etl.failure("app.yaml")


@needs_cue
@pytest.mark.parametrize("schema", [
    "database: password: string @secret()\nreplica: database\n",
    "database: password: string @secret()\nothers: [string]: database\n",
])
def test_a_secret_that_arrives_through_a_reference_fails_the_file(repo, schema):
    (repo / "app.yaml.cue").write_text(schema, encoding="utf-8")
    content = "database: {password: x}\nreplica: {password: keep-me}\nothers: {a: {password: keep-me}}\n"
    etl, asked = _etl(repo, content, {"strict_validation": False})
    assert etl.files == [] and asked == []
    assert "through a reference or a pattern" in etl.failure("app.yaml")


@needs_cue
def test_a_section_where_a_secret_is_expected_fails_the_file(repo):
    (repo / "app.yaml.cue").write_text("database: password: _ @secret()\n", encoding="utf-8")
    etl, asked = _etl(repo, "database:\n  password: {a: b}\n", {"strict_validation": False})
    assert etl.files == [] and asked == []
    assert "a section or a list" in etl.failure("app.yaml")


@needs_cue
def test_a_nested_schema_sees_the_names_the_file_wrote(repo):
    (repo / "app.yaml.cue").write_text("database: host: string\n", encoding="utf-8")
    etl, _ = _etl(repo, "database: {host: h}\n", {"variables_map": {"DB_HOST": "database.host"}})
    assert etl.files[0].validation == "ok" and etl.files[0].flat_data == {"DB_HOST": "h"}


@needs_cue
def test_vt_validate_follows_the_rules_shape(repo):
    from app import cli_ops

    rule = {"schema_shape": "nested", "variables_map": {"DB_HOST": "database.host"}}
    (repo / "app.yaml.cue").write_text("database: host: string\n", encoding="utf-8")

    class _Manager(_Schemas):
        pass

    with (patch("app.schema_registry.manager.get_schema_manager", return_value=_Manager(repo)),
          patch("app.pipeline.schema_utils.rule_config_for_datasource", return_value=rule)):
        ok = cli_ops.validate_content(file_path="app.yaml", content="database: {host: h}\n", fmt="yaml",
                                      datasource="mongo", tenant_id="acme")
        bad = cli_ops.validate_content(file_path="app.yaml", content="database: {hots: h}\n", fmt="yaml",
                                       datasource="mongo", tenant_id="acme")
        (repo / "app.yaml.cue").write_text("#D: {host: string @secret()}\ndatabase: #D\n", encoding="utf-8")
        refused = cli_ops.validate_content(file_path="app.yaml", content="database: {host: h}\n", fmt="yaml",
                                           datasource="mongo", tenant_id="acme")
    assert ok[0] == "ok", ok
    assert bad[0] == "failed" and "database.host" in bad[1][-1]
    assert refused[0] == "failed" and "is inside the definition" in refused[1][-1]


# ── a shape that is not one ──────────────────────────────────────────────────

def test_a_rule_with_an_unknown_shape_is_refused():
    rule = {"platform": "gitea", "datasource": "mongo", "file_name": "a.yaml", "branch_as_env": True}
    assert refusal({**rule, "schema_shape": "nested"}) == refusal({**rule, "schema_shape": "flat"}) == ""
    assert "use flat or nested" in refusal({**rule, "schema_shape": "deep"})
