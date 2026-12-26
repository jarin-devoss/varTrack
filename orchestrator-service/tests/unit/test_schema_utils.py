"""CLI sync finds its rule by tenant, datasource and — when several platforms write to it — platform."""
import pytest

from app.pipeline import schema_utils
from app.schema_registry import manager as registry


@pytest.fixture
def mgr(monkeypatch, tmp_path):
    monkeypatch.setattr(registry.settings, "SCHEMA_CACHE_DIR", tmp_path)
    m = registry.SchemaRegistryManager()
    m._entries["default:schemas"] = registry._TenantEntry(
        tenant_id="default", repo_url="r", branch="main", local_path=tmp_path,
        rules=[
            {"platform": "github", "datasource": "mongo", "file_name": "app.yaml", "branch_map": {"main": "production"}},
            {"platform": "gitea", "datasource": "mongo", "file_name": "other.yaml", "branch_map": {"main": "production"}},
            {"platform": "github", "datasource": "redis", "branch_map": {"main": "production"}, "file_name": "app.yaml"},
        ],
    )
    monkeypatch.setattr(registry, "_manager_instance", m)
    return m


def test_the_rule_for_the_datasource_is_found(mgr):
    assert schema_utils.rule_config_for_datasource("default", "redis") == {"platform": "github", "datasource": "redis", "branch_map": {"main": "production"}, "file_name": "app.yaml", "tenant_id": "default"}


def test_with_rules_on_several_platforms_the_platform_picks_the_rule(mgr):
    assert schema_utils.rule_config_for_datasource("default", "mongo", "github")["file_name"] == "app.yaml"
    assert schema_utils.rule_config_for_datasource("default", "mongo", "gitea")["file_name"] == "other.yaml"
    assert schema_utils.rule_config_for_datasource("default", "mongo", "gitlab") is None


def test_with_rules_on_several_platforms_and_none_named_nothing_is_guessed(mgr):
    with pytest.raises(schema_utils.AmbiguousRule, match="github, gitea|gitea, github"):
        schema_utils.rule_config_for_datasource("default", "mongo")


def test_a_platform_is_not_needed_when_one_rule_writes_to_the_datasource(mgr):
    assert schema_utils.rule_config_for_datasource("default", "redis", "github") == {"platform": "github", "datasource": "redis", "branch_map": {"main": "production"}, "file_name": "app.yaml", "tenant_id": "default"}
    assert schema_utils.rule_config_for_datasource("default", "redis", "gitea") is None


def test_an_unknown_datasource_or_tenant_has_no_rule(mgr):
    assert schema_utils.rule_config_for_datasource("default", "s3") is None
    assert schema_utils.rule_config_for_datasource("acme", "mongo") is None


def test_the_loaded_rules_are_used_when_the_schema_repo_cannot_be_refreshed(mgr, monkeypatch):
    def offline(*a, **kw):
        raise OSError("git unreachable")

    monkeypatch.setattr(mgr, "get_or_clone", offline)
    assert schema_utils.rule_config_for_datasource("default", "redis") is not None


def test_every_rule_of_a_platform_is_listed_for_a_push(mgr):
    rules = schema_utils.rules_on_platform("github")
    assert sorted(r["datasource"] for r in rules) == ["mongo", "redis"]
    assert all(r["platform"] == "github" and r["tenant_id"] == "default" for r in rules)


def test_a_platform_no_rule_uses_lists_none(mgr):
    assert schema_utils.rules_on_platform("gitlab") == []


def test_rules_of_two_tenants_with_one_name_are_both_listed(mgr):
    mgr._entries["acme:schemas"] = registry._TenantEntry(
        tenant_id="acme", repo_url="r2", branch="main", local_path=mgr._entries["default:schemas"].local_path,
        rules=[{"platform": "github", "datasource": "mongo", "file_name": "acme.yaml", "branch_map": {"main": "production"}}],
    )
    mongo = [r for r in schema_utils.rules_on_platform("github") if r["datasource"] == "mongo"]
    assert sorted(r["tenant_id"] for r in mongo) == ["acme", "default"]


def test_a_tenant_not_loaded_yet_is_loaded_before_its_rules_are_listed(mgr, monkeypatch):
    loaded = []
    monkeypatch.setattr(mgr, "list_tenant_ids", lambda: ["default", "late"])
    monkeypatch.setattr(mgr, "get_or_clone", lambda tid: loaded.append(tid))
    monkeypatch.setattr(schema_utils, "_reloaded_at", {})
    schema_utils.rules_on_platform("github")
    assert loaded == ["late"]      # the loaded tenant is left alone


def test_a_tenant_that_keeps_failing_to_load_is_not_asked_on_every_push(mgr, monkeypatch):
    loaded = []
    monkeypatch.setattr(mgr, "list_tenant_ids", lambda: ["late"])
    monkeypatch.setattr(mgr, "get_or_clone", lambda tid: loaded.append(tid))
    monkeypatch.setattr(schema_utils, "_reloaded_at", {})
    schema_utils.rules_on_platform("github")
    schema_utils.rules_on_platform("github")
    assert loaded == ["late"]
