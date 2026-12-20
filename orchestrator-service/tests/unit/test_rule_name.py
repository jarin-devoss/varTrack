"""
A rule is named: its datasource's name unless it has one of its own, so several rules may share a datasource.
The pipeline carries that name where it used to carry the datasource's; what is derived from the server a rule
writes to (its sink, its settings, where it writes) still comes from the rule's datasource field.
"""
from __future__ import annotations

import pytest

from app.pipeline import datasource_settings as ds
from app.pipeline import rule_layers
from app.pipeline.destinations import destination_of
from app.pipeline.sinks import create_sink
from app.pipeline.sinks.mongo import MongoSink
from app.pipeline.sinks.settings import for_rule, server_of
from app.ui import views

CUE = {
    "datasources": [{"mongo": {"endpoint": "mongodb://mongo:27017", "database": "vt", "collection": "vars"}}],
}


@pytest.fixture(autouse=True)
def bundle(monkeypatch):
    monkeypatch.setattr(ds, "_bundle", lambda: CUE)


def test_a_rules_server_is_its_datasource_field_not_its_name():
    assert server_of({"datasource": "mongo", "name": "mongo-kv"}, "mongo-kv") == "mongo"
    assert server_of({}, "redis") == "redis"
    assert server_of(None, "redis") == "redis"


def test_the_name_identifies_a_rule_to_the_ui_and_the_ledger():
    assert views.rule_name({"platform": "gitea", "datasource": "mongo"}) == "gitea/mongo"
    assert views.rule_name({"platform": "gitea", "datasource": "mongo", "name": "mongo-kv"}) == "gitea/mongo-kv"
    assert rule_layers.rule_name({"datasource": "mongo", "name": "mongo-kv"}) == "mongo-kv"


def test_a_sink_is_built_for_the_datasource_the_named_rule_writes_to():
    rule = {"platform": "gitea", "datasource": "mongo", "name": "mongo-kv"}
    sink = create_sink(datasource="mongo-kv", rule_config=rule, tenant_id="acme")
    assert isinstance(sink, MongoSink)
    assert for_rule(rule, "mongo-kv").name == "mongo"


def test_where_a_named_rule_writes_follows_its_datasources_settings():
    rule = {"platform": "gitea", "datasource": "mongo", "name": "mongo-kv"}
    named = destination_of("mongo-kv", rule, "acme", "production")
    assert named == destination_of("mongo", {**rule, "name": ""}, "acme", "production")


def test_two_rules_on_one_datasource_keep_their_documents_and_rows_apart():
    from app.pipeline.sinks.settings import Settings
    from app.pipeline.sinks.sql import SqlSink

    kv = {"datasource": "mongo", "name": "mongo-kv"}
    docs = {"datasource": "mongo", "name": "mongo-docs"}
    mongo = Settings.of("mongo")
    assert MongoSink.key_space(mongo, kv, "acme", "production") == "acme/mongo/mongo-kv/production"
    assert MongoSink.key_space(mongo, kv, "acme", "production") != MongoSink.key_space(mongo, docs, "acme", "production")
    sql = Settings.of("sql", engine="postgres")
    assert SqlSink.key_space(sql, {**kv, "datasource": "sql"}, "acme", "production") != \
        SqlSink.key_space(sql, {**docs, "datasource": "sql"}, "acme", "production")
    # an unnamed rule is named by its datasource
    assert MongoSink.key_space(mongo, {"datasource": "mongo"}, "acme", "production") == "acme/mongo/mongo/production"


def test_the_rule_view_says_how_a_rule_stores_its_values():
    from app.ui import views

    kv = views.rule_base({"platform": "gitea", "datasource": "mongo", "name": "mongo-kv",
                          "update_strategy": "STRATEGY_KEY_VALUE"}, "acme")
    assert (kv["name"], kv["datasource"], kv["updateStrategy"]) == ("gitea/mongo-kv", "mongo", "STRATEGY_KEY_VALUE")
    plain = views.rule_base({"platform": "gitea", "datasource": "redis", "data_structure": "STRING"}, "acme")
    assert (plain["name"], plain["updateStrategy"], plain["dataStructure"]) == ("gitea/redis", "", "STRING")
