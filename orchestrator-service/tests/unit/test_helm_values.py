"""The Helm values file: the file's own types and lists, one file per environment, and drift that reads them back."""
import pytest
import yaml

from app.parsers import loader
from app.pipeline import rule_layers, transformer
from app.pipeline.env_resolver import several_environments
from app.pipeline.sinks import settings as sink_settings
from app.pipeline.sinks.helm import HelmSink
from app.pipeline.sinks.settings import Settings
from app.pipeline.sinks.strategies.helm import UpgradeStrategy
from app.utils.enums.sync_mode import SyncMode

SOURCE = """replicaCount: 3
enabled: false
hosts: [a, b]
ratio: 0.5
nothing: null
version: "1.10"
podAnnotations:
  prometheus.io/scrape: "true"
"""
TYPED = {"replicaCount": 3, "enabled": False, "hosts": ["a", "b"], "ratio": 0.5, "nothing": None, "version": "1.10",
         "podAnnotations": {"prometheus.io/scrape": "true"}}
TWO_ENVS = {"branch_map": {"main": "production", "develop": "staging"}}


def _sink(tmp_path, name="values.yaml", rule=None, **fields):
    return HelmSink(settings=Settings.of("helm", values_file_path=str(tmp_path / name), **fields), rule_config=rule)


def _sync(sink, text=SOURCE, file_path="app.yaml", env="production", sync_mode=SyncMode.GIT_UPSERT_ALL):
    """One sync of *text* as the pipeline hands it to a sink; the flat keys Git has."""
    parsed = loader.load(text, file_path)
    flat = transformer._flatten(parsed)
    result = sink.write(flat_data=flat, data=transformer.file_shape(parsed, flat, {}), source_text=text,
                        sync_mode=sync_mode, datasource="helm", env=env, repo="acme/config", branch="main",
                        commit_sha="a" * 40, file_path=file_path)
    return flat, result


def _written(path):
    values = yaml.safe_load(path.read_text(encoding="utf-8"))
    meta = values.pop("_vartrack")
    assert meta["app.kubernetes.io/managed-by"] == "vartrack"
    return values


def test_the_values_keep_the_types_and_lists_the_file_has(tmp_path):
    _sync(_sink(tmp_path))
    assert _written(tmp_path / "values.yaml") == TYPED


def test_what_was_written_is_not_drift(tmp_path):
    sink = _sink(tmp_path)
    flat, _ = _sync(sink)
    assert sink.read_values(list(flat), "helm", "production") == flat
    _, again = _sync(sink, sync_mode=SyncMode.GIT_SMART_REPAIR)
    assert again["written"] == 0


def test_each_environment_has_its_own_file(tmp_path):
    sink = _sink(tmp_path, "values-{env}.yaml", rule=TWO_ENVS)
    _sync(sink, "replicas: 6\n", env="production")
    _sync(sink, "replicas: 1\n", env="staging")
    assert _written(tmp_path / "values-production.yaml") == {"replicas": 6}
    assert _written(tmp_path / "values-staging.yaml") == {"replicas": 1}
    assert sink.read_values(["replicas"], "helm", "staging") == {"replicas": "1"}
    assert sink.read_values(["replicas"], "helm", "pr-7") == {}


@pytest.mark.parametrize("env,name", [("feature/x", "feature_x"), ("..", "_"), (".", "_"), ("../../etc", ".._.._etc")])
def test_an_environments_name_stays_inside_the_path(tmp_path, env, name):
    sink = _sink(tmp_path, "values-{env}.yaml")
    assert sink._strategy.path_for(env) == str(tmp_path / f"values-{name}.yaml")


def test_a_key_value_file_is_nested_by_its_dots_and_stays_text(tmp_path):
    _sync(_sink(tmp_path), "image.tag=1.25\nreplicaCount=3\n", "app.env")
    assert _written(tmp_path / "values.yaml") == {"image": {"tag": "1.25"}, "replicaCount": "3"}


@pytest.mark.parametrize("prefix", ["app", "app.db"])
def test_values_prefix_takes_the_part_of_the_tree_under_it(tmp_path, prefix):
    sink = _sink(tmp_path, values_prefix=prefix)
    _sync(sink, "app:\n  db:\n    port: 5432\n    tags: [a]\nother: 1\n")
    expected = {"port": 5432, "tags": ["a"]}
    assert _written(tmp_path / "values.yaml") == (expected if prefix == "app.db" else {"db": expected})
    assert sink.read_values(["app.db.port", "app.db.tags.0"], "helm", "production") == {
        "app.db.port": "5432", "app.db.tags.0": "a"}


@pytest.mark.parametrize("rule,several", [
    ({}, False),
    ({"branch_map": {"main": "production"}}, False),
    ({"branch_map": {"main": "production", "hotfix": "production"}}, False),
    ({"file_path_map": {"production": "a.yaml"}, "branch_map": {"main": "production"}}, False),
    (TWO_ENVS, True),
    ({"file_path_map": {"production": "a.yaml", "staging": "b.yaml"}}, True),
    ({"branch_as_env": True}, True),
    ({"pr_as_env": True}, True),
    ({"tag_as_env": True}, True),
])
def test_which_rules_have_several_environments(rule, several):
    assert several_environments(rule) is several


def _rule(**options):
    return {"platform": "github", "datasource": "helm", "file_name": "app.yaml", **options}


def test_environments_that_would_share_a_values_file_are_refused_when_the_rule_loads():
    why = rule_layers.refusal(_rule(**TWO_ENVS))
    assert why.startswith("github/helm: the rule has several environments") and "values-{env}.yaml" in why
    assert rule_layers.refusal(_rule(branch_map={"main": "production"})) == ""


@pytest.mark.parametrize("fields", [{"values_file_path": "values-{env}.yaml"},
                                    {"upgrade_strategy": "INSTALL_OR_UPGRADE"}])
def test_a_file_per_environment_or_a_helm_upgrade_is_not_refused(monkeypatch, fields):
    monkeypatch.setattr(sink_settings, "for_rule", lambda rule, datasource=None: Settings.of("helm", **fields))
    assert rule_layers.refusal(_rule(**TWO_ENVS)) == ""


def test_a_rule_that_met_its_second_environment_later_is_refused_by_the_sink(tmp_path):
    with pytest.raises(ValueError, match="several environments"):
        _sink(tmp_path, rule=TWO_ENVS)


def test_a_values_file_passed_to_helm_upgrade_is_typed_and_reads_back_without_drift(monkeypatch):
    sink = HelmSink(settings=Settings.of("helm", upgrade_strategy="INSTALL_OR_UPGRADE", chart_name="./chart"),
                    rule_config={"helm_values_mode": "file"})
    assert isinstance(sink._strategy, UpgradeStrategy)
    passed = {}

    def run(cmd, **_):
        with open(cmd[cmd.index("--values") + 1], encoding="utf-8") as fh:
            passed.update(yaml.safe_load(fh))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(sink._strategy, "_helm", "helm")
    monkeypatch.setattr("app.pipeline.sinks.strategies.helm.upgrade.subprocess.run", run)
    flat, _ = _sync(sink)
    assert passed == TYPED

    sink._release_values = lambda env: passed
    assert sink.read_values(list(flat), "helm", "production") == flat
