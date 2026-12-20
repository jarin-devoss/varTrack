"""
How a rule stores its values is the rule's update_strategy, and which ones a sink can hold is checked when the rule
loads (rule_layers.refusal), as libs/go/bundle checks config.cue's.
"""
from __future__ import annotations

import pytest

from app.pipeline import rule_layers, rule_strategies
from app.pipeline.sinks.base import strategy_of

BASE = {"platform": "gitea", "file_name": "app.yaml", "branch_map": {"main": "production"}}


@pytest.mark.parametrize("datasource,strategy", [
    ("mongo", "STRATEGY_KEY_VALUE"), ("mongo", "STRATEGY_DOCUMENT"), ("mongo", "STRATEGY_FILE"), ("mongo", "STRATEGY_SCHEMA"),
    ("mongo-orders", ""), ("zookeeper", "STRATEGY_KEY_VALUE"), ("zookeeper", ""),
    ("s3", "STRATEGY_KEY_VALUE"), ("s3", "STRATEGY_DOCUMENT"), ("s3", "STRATEGY_FILE"),
    ("linux_server", "STRATEGY_FILE"), ("linux_server-web", ""),
    ("sql", "STRATEGY_KEY_VALUE"), ("sql", "STRATEGY_FILE"), ("sql", "STRATEGY_SCHEMA"),
    ("redis", ""), ("configmap", ""), ("helm", ""),
])
def test_a_strategy_a_sink_holds_is_allowed(datasource, strategy):
    assert rule_strategies.problem({**BASE, "datasource": datasource, "update_strategy": strategy}) == ""


@pytest.mark.parametrize("datasource,strategy", [
    ("zookeeper", "STRATEGY_DOCUMENT"), ("zookeeper", "STRATEGY_FILE"), ("s3", "STRATEGY_SCHEMA"),
    ("linux_server", "STRATEGY_KEY_VALUE"), ("linux_server", "STRATEGY_DOCUMENT"), ("sql", "STRATEGY_DOCUMENT"),
    ("redis", "STRATEGY_FILE"), ("configmap", "STRATEGY_KEY_VALUE"), ("helm", "STRATEGY_DOCUMENT"),
])
def test_a_strategy_a_sink_cannot_hold_is_refused_and_says_what_it_can(datasource, strategy):
    why = rule_strategies.problem({**BASE, "datasource": datasource, "update_strategy": strategy})
    assert why.startswith(f"a {datasource.split('-')[0]} datasource stores ") and f"not {strategy}" in why
    assert "update_strategy is" in why


def test_the_refusal_is_part_of_why_a_rule_is_refused():
    rule = {**BASE, "datasource": "zookeeper", "update_strategy": "STRATEGY_DOCUMENT"}
    assert "a zookeeper datasource stores a znode per key" in rule_layers.refusal(rule)
    assert rule_layers.refusal({**rule, "update_strategy": "STRATEGY_KEY_VALUE"}) == ""


def test_data_structure_is_for_a_redis_rule():
    assert rule_strategies.problem({**BASE, "datasource": "redis", "data_structure": "JSON"}) == ""
    assert "redis datasource, not a mongo one" in rule_strategies.problem({**BASE, "datasource": "mongo", "data_structure": "JSON"})


def test_strategy_of_reads_a_name_a_number_or_nothing():
    assert strategy_of(None) == strategy_of({}) == "STRATEGY_UNSPECIFIED"
    assert strategy_of({"update_strategy": "STRATEGY_FILE"}) == "STRATEGY_FILE"
    assert strategy_of({"update_strategy": 1}) == "STRATEGY_KEY_VALUE"
    with pytest.raises(ValueError):
        strategy_of({"update_strategy": "STRATEGY_BLOB"})
