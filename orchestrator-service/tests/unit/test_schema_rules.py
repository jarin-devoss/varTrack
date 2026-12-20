"""
tests/unit/test_schema_rules.py

What a rule whose datasource is given a database's structure (STRATEGY_SCHEMA) is held to: every file checked,
no pull request or tag, no renames, nothing a repository's vartrack.json can loosen, and no local `vt sync`.
"""
from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

for _m in ("vartrack_core", "pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

from app.pipeline import repo_overrides, schema_rules
from app.pipeline import validator as validator_mod
from app.pipeline.models import PayloadContext
from app.pipeline.rule_layers import refusal
from app.pipeline.sinks.settings import Settings
from app.pipeline.stage_etl import run_stage_etl

SCHEMA_DATASOURCE = "mongo-schema"


@pytest.fixture(autouse=True)
def datasources(monkeypatch):
    """config.cue's datasources: one Mongo given a structure, one given config values."""
    blocks = {
        SCHEMA_DATASOURCE: Settings.of("mongo", SCHEMA_DATASOURCE),
        "mongo": Settings.of("mongo", "mongo"),
        "sql-orders": Settings.of("sql", "sql-orders"),
        "sql-config": Settings.of("sql", "sql-config"),
    }
    monkeypatch.setattr("app.pipeline.sinks.settings.load", lambda name, rule=None, bundle=None: blocks.get(name))


def rule(**more):
    """A rule of the datasource given (the Mongo and SQL ones named for a structure say STRATEGY_SCHEMA: how a
    rule stores is the rule's to say)."""
    made = {"platform": "gitea", "datasource": SCHEMA_DATASOURCE, "file_name": "db.yaml",
            "branch_map": {"main": "production"}, **more}
    if made["datasource"] in (SCHEMA_DATASOURCE, "sql-orders"):
        made.setdefault("update_strategy", "STRATEGY_SCHEMA")
    return made


def test_only_a_datasource_given_a_structure_is_one():
    assert schema_rules.is_schema_rule(rule())
    assert not schema_rules.is_schema_rule(rule(datasource="mongo"))
    assert not schema_rules.is_schema_rule(rule(datasource="redis"))
    assert schema_rules.is_schema_rule(rule(datasource="sql-orders"))
    assert not schema_rules.is_schema_rule(rule(datasource="sql-config"))      # a row for each key, unless it says otherwise
    assert schema_rules.strict_of(rule(strict_validation=False))
    assert not schema_rules.strict_of(rule(datasource="mongo"))


@pytest.mark.parametrize("option, value, why", [
    ("pr_as_env", True, "a pull request or a tag never changes a database"),
    ("tag_as_env", True, "a pull request or a tag never changes a database"),
    ("variables_map", {"a": "b"}, "applied as it is written"),
])
def test_a_schema_rule_is_refused_when_it_loads(option, value, why):
    assert why in refusal(rule(**{option: value}))
    assert refusal(rule(**{option: value}, datasource="mongo")) == ""


@pytest.mark.parametrize("option, value", [("branch_as_env", True), ("file_path_map", {"production": "db.yaml"})])
@pytest.mark.parametrize("datasource", [SCHEMA_DATASOURCE, "sql-orders"])
def test_a_schema_rule_any_branch_could_feed_is_refused(option, value, datasource):
    """Either one sends a push to any branch into the database; only branch_map names the branches."""
    why = refusal(rule(datasource=datasource, **{option: value}))
    assert "a push to any branch could change the database" in why and option in why
    assert refusal(rule(datasource="mongo", **{option: value})) == ""


def test_adopt_names_an_environment_of_a_sql_rule_and_nothing_else():
    adopt = {"production": {"through": "0002_orders", "shape": "a" * 64}}
    assert refusal(rule(datasource="sql-orders", adopt=adopt)) == ""
    why = refusal(rule(datasource="sql-orders", adopt={"staging": adopt["production"]}))
    assert why.endswith("adopt names staging, which is not an environment of the rule (branch_map names production)")
    for datasource in (SCHEMA_DATASOURCE, "mongo", "redis"):
        assert refusal(rule(datasource=datasource, adopt=adopt)).endswith(
            "adopt applies to a sql rule only: it takes over a database that is already live")
    assert refusal(rule(datasource="sql-orders", adopt={})) == ""


def test_a_schema_rule_with_prune_and_self_heal_loads_on_mongo():
    assert refusal(rule(prune=True, self_heal=True)) == ""


class _Schemas:
    def __init__(self, root):
        self.root = root

    def current_schema_root(self, tenant_id):
        return self.root

    def schema_commit(self, tenant_id):
        return "c0ffee"


def sync(tmp_path, monkeypatch, content, rule_config, *, pr=None, tag=None, cue_passes=True, cue=True):
    monkeypatch.setattr(validator_mod.Validator, "_is_cue_available", lambda self: cue)
    monkeypatch.setattr(validator_mod.Validator, "_run_cue_vet",
                        lambda self, *a, **k: None if cue_passes else "boom")
    ctx = PayloadContext(platform="gitea", repo_url="https://git/acme/db", ref="refs/heads/main", branch="main",
                         commit_sha="abc", tag=tag, pr_number=pr, rule_config={"root_key": "", **rule_config},
                         parsed_payload={})
    with (patch("app.pipeline.stage_etl.collect_files", return_value=[("db.yaml", content)]),
          patch("app.schema_registry.manager.get_schema_manager", return_value=_Schemas(tmp_path))):
        return run_stage_etl(ctx, datasource=rule_config["datasource"], tenant_id="acme")


CONTENT = "collections:\n  users:\n    indexes: {}\n    validator: {required: [email]}\n"


@pytest.mark.parametrize("pr, tag, what", [("7", None, "a pull request"), (None, "v1", "a tag")])
def test_a_pull_request_or_tag_feeds_nothing_even_from_a_mapped_branch_name(tmp_path, monkeypatch, pr, tag, what):
    """A fork's pull request can come from a branch called main, which branch_map sends to production."""
    (tmp_path / "db.yaml.cue").write_text("{}\n")
    mapped = rule()
    etl = sync(tmp_path, monkeypatch, CONTENT, mapped, pr=pr, tag=tag)
    assert etl.files == [] and etl.errors == []
    assert what in etl.unfed["db.yaml"]
    # The same event on a config-values rule is as it was.
    other = sync(tmp_path, monkeypatch, CONTENT, {**mapped, "datasource": "mongo", "update_strategy": ""}, pr=pr, tag=tag)
    assert [f.env for f in other.files] == ["production"]


@pytest.mark.parametrize("extra", [{}, {"schema_map": [{"match": "*.yaml", "schema": "none"}]}],
                         ids=["no schema", "mapped to none"])
def test_a_file_no_schema_checks_never_reaches_a_database(tmp_path, monkeypatch, extra):
    etl = sync(tmp_path, monkeypatch, CONTENT, rule(strict_validation=False, **extra))
    assert etl.files == [] and etl.errors == ["db.yaml"]


def test_a_failed_check_fails_the_file_whatever_strict_validation_says(tmp_path, monkeypatch):
    (tmp_path / "db.yaml.cue").write_text("{}\n")
    etl = sync(tmp_path, monkeypatch, CONTENT, rule(strict_validation=False), cue_passes=False)
    assert etl.files == [] and "boom" in etl.failure("db.yaml")


def test_a_check_that_cannot_run_fails_the_file_even_in_degraded_mode(tmp_path, monkeypatch):
    (tmp_path / "db.yaml.cue").write_text("{}\n")
    monkeypatch.setattr("app.dependencies.allowed", lambda mode: True)
    monkeypatch.setattr("app.dependencies.mode_on", lambda *a: None)
    etl = sync(tmp_path, monkeypatch, CONTENT, rule(), cue=False)
    assert etl.files == [] and "unchecked" in etl.failure("db.yaml")


def test_a_checked_file_is_passed_on_as_it_is_written(tmp_path, monkeypatch):
    (tmp_path / "db.yaml.cue").write_text("{}\n")
    [f] = sync(tmp_path, monkeypatch, CONTENT, rule()).files
    assert f.data == {"collections": {"users": {"indexes": {}, "validator": {"required": ["email"]}}}}


def test_a_repository_cannot_say_where_a_database_change_comes_from(monkeypatch, caplog):
    theirs = {"branch_map": {"my-branch": "production"}, "file_path_map": {"production": "x.yaml"},
              "branch_as_env": True, "pr_as_env": True, "strict_validation": False, "schema_shape": "flat",
              "variables_map": {"a": "b"}, "root_key": "db"}
    extractor = MagicMock()
    extractor.return_value.extract_file.return_value = json.dumps(theirs)
    monkeypatch.setattr("app.pipeline.git_extractor.GitExtractor", extractor)
    monkeypatch.setattr("app.pipeline.git_credentials.credential_for", lambda *a: None)
    base = rule(schema_shape="nested")
    ctx = PayloadContext(platform="gitea", repo_url="u", ref="refs/heads/my-branch", branch="my-branch",
                         commit_sha="abc", tag=None, pr_number=None, rule_config=base, parsed_payload={})

    merged = repo_overrides.apply_repo_overrides(ctx).rule_config
    assert merged == {**base, "root_key": "db"}          # where the file sits is still the repository's to say
    assert "may not set" in caplog.text

    plain = repo_overrides.apply_repo_overrides(
        PayloadContext(platform="gitea", repo_url="u", ref="r", branch="my-branch", commit_sha="abc", tag=None,
                       pr_number=None, rule_config=rule(datasource="mongo"), parsed_payload={})).rule_config
    assert plain["branch_map"] == {"main": "production", "my-branch": "production"}


@pytest.mark.parametrize("dry_run, refused", [(False, True), (True, False)])
def test_vt_sync_of_a_local_file_is_refused_and_its_dry_run_is_not(dry_run, refused):
    from app.tasks import etl

    with (patch.object(etl.process_cli_sync_task, "update_state"),
          patch("app.monitoring.tracer.start_webhook_span", return_value=MagicMock()),
          patch("app.pipeline.repo_scope.branch_for", return_value=None),         # what comes after the refusal
          patch("app.pipeline.schema_utils.rule_config_for_datasource", return_value=rule())):
        result = etl.process_cli_sync_task.run(datasource=SCHEMA_DATASOURCE, env="production", file_path="db.yaml",
                                               content=CONTENT, dry_run=dry_run, tenant_id="acme")
    assert result["state"] == "FAILED"
    assert ("synced from Git only" in result["message"]) is refused
