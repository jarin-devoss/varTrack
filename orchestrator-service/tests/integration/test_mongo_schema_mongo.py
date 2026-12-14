"""
tests/integration/test_mongo_schema_mongo.py

The MongoDB schema sink against real servers: what index_information and listCollections give back (which the unit
tests, tests/unit/test_mongo_schema.py, only model), transactions, and a server without them.

Skipped unless VARTRACK_TEST_MONGO (a replica set) or VARTRACK_TEST_MONGO_STANDALONE names a server to use (a
throwaway one: databases named vt_test_* are created and dropped):

    docker run --rm -d --name rs -p 27117:27017 mongo:7 --replSet rs0
    docker exec rs mongosh --eval 'rs.initiate()'
    docker run --rm -d -p 27118:27017 mongo:7
    VARTRACK_TEST_MONGO="mongodb://localhost:27117/?directConnection=true" \
    VARTRACK_TEST_MONGO_STANDALONE="mongodb://localhost:27118" \
        python -m pytest tests/integration/test_mongo_schema_mongo.py
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
import yaml

# tests/conftest.py puts a stand-in for pymongo in sys.modules before any test is imported; this file needs the
# real client, so it takes it and puts the stand-in back.
_STUBBED = ("pymongo", "pymongo.errors", "pymongo.operations")
_stand_ins = {name: sys.modules.pop(name) for name in _STUBBED if name in sys.modules}
try:
    import pymongo as real_pymongo
    import pymongo.errors
    import pymongo.operations
    _real = {name: sys.modules[name] for name in _STUBBED}
except ImportError:                                           # pragma: no cover
    real_pymongo, _real = None, {}
finally:
    sys.modules.update(_stand_ins)

from app.pipeline import push_attempts, transformer  # noqa: E402
from app.pipeline.sinks.mongo_schema import (  # noqa: E402
    HISTORY, MongoSchemaSink, SchemaSyncError,
)
from app.pipeline.sinks.settings import Settings  # noqa: E402

SERVERS = {"replica-set": os.environ.get("VARTRACK_TEST_MONGO", ""),
           "standalone": os.environ.get("VARTRACK_TEST_MONGO_STANDALONE", "")}

FILE = "db/schema.yaml"

SCHEMA = """
collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], unique: true}
      seen_1: {keys: [{field: seen_at, order: -1}], expire_after_seconds: 3600, sparse: true}
    validator:
      required: [email]
      properties:
        email: {bsonType: string}
        tags: {bsonType: [array, "null"]}
  audit: {}
migrations:
  "0001_backfill_phone":
    collection: users
    filter: {phone: {$exists: false}}
    update: {$set: {phone: null}}
  "0002_count_up":
    collection: users
    filter: {}
    update: {$inc: {version: 1}}
"""


@pytest.fixture(params=sorted(SERVERS))
def server(request, monkeypatch):
    url = SERVERS[request.param]
    if not url or real_pymongo is None:
        pytest.skip(f"no {request.param} server is set")
    for name, module in _real.items():
        monkeypatch.setitem(sys.modules, name, module)
    name = f"vt_test_{uuid.uuid4().hex[:8]}"
    client = real_pymongo.MongoClient(url)
    yield request.param, url, name, client[name]
    client.drop_database(name)
    client.close()


def _sink(url, database, *, prune=False):
    rule = {"platform": "gh", "datasource": "mongo", "destination_template": database, "prune": prune}
    return MongoSchemaSink(settings=Settings.of("mongo", update_strategy="STRATEGY_SCHEMA", endpoint=url),
                           rule_config=rule)


def _data():
    return yaml.safe_load(SCHEMA)


def _sync(sink, data, commit="a" * 40):
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="mongo",
                      env="production", repo="acme/shop", branch="main", commit_sha=commit, file_path=FILE)


def test_create_then_nothing_then_reads_back_as_the_file(server):
    _kind, url, name, db = server
    db["users"].insert_one({"email": "a@example.com"})
    sink = _sink(url, name)
    data = _data()

    first = _sync(sink, data)
    assert "create index users.email_1" in first["note"]
    assert set(db.list_collection_names()) == {"users", "audit", HISTORY}
    user = db["users"].find_one({})
    assert (user["phone"], user["version"]) == (None, 1)

    again = _sync(sink, data)
    assert (again["written"], again["note"]) == (0, "")
    assert db["users"].find_one({})["version"] == 1                  # $inc ran once

    flat = transformer._flatten(data)
    assert sink.read_values(flat, "mongo", "production") == flat
    with pytest.raises(real_pymongo.errors.WriteError):
        db["users"].insert_one({"email": 7})
    sink.close()


def test_a_dropped_index_is_drift_and_the_next_sync_puts_it_back(server):
    _kind, url, name, db = server
    sink = _sink(url, name)
    data = _data()
    _sync(sink, data)
    db["users"].drop_index("email_1")
    flat = transformer._flatten(data)
    missing = sorted(k for k in flat if k not in sink.read_values(flat, "mongo", "production"))
    assert missing and all(k.startswith("collections.users.indexes.email_1.") for k in missing)
    assert _sync(sink, data)["note"] == "create index users.email_1"
    assert db["users"].index_information()["email_1"]["unique"] is True
    sink.close()


def test_a_changed_index_needs_force_and_a_changed_validator_does_not(server):
    _kind, url, name, db = server
    sink = _sink(url, name)
    data = _data()
    _sync(sink, data)

    data["collections"]["users"]["validator"]["required"] = ["email", "phone"]
    assert _sync(sink, data)["note"] == "change the validator of users"

    data["collections"]["users"]["indexes"]["email_1"]["unique"] = False
    with pytest.raises(SchemaSyncError, match="force: true"):
        _sync(sink, data)
    assert db["users"].index_information()["email_1"]["unique"] is True

    data["collections"]["users"]["indexes"]["email_1"]["force"] = True
    assert _sync(sink, data)["note"] == "rebuild index users.email_1 (force)"
    assert "unique" not in db["users"].index_information()["email_1"]
    assert _sync(sink, data)["note"] == ""
    sink.close()


def test_prune_drops_what_the_file_does_not_name(server):
    _kind, url, name, db = server
    sink = _sink(url, name, prune=True)
    data = _data()
    _sync(sink, data)
    db["users"].create_index([("by_hand", 1)], name="by_hand")
    assert _sync(sink, data)["note"] == "drop index users.by_hand"
    assert "by_hand" not in db["users"].index_information()
    sink.close()


def test_an_index_that_cannot_be_built_takes_the_others_back(server):
    _kind, url, name, db = server
    db["users"].insert_many([{"email": "same@example.com"}, {"email": "same@example.com"}])
    sink = _sink(url, name)
    data = _data()
    data["collections"]["users"]["indexes"] = {
        "seen_1": {"keys": [{"field": "seen_at", "order": 1}]},
        "email_1": {"keys": [{"field": "email", "order": 1}], "unique": True},
    }
    with pytest.raises(SchemaSyncError, match="E11000") as failure:
        _sync(sink, data)
    assert push_attempts.is_passing(failure.value) is False
    assert list(db["users"].index_information()) == ["_id_"]
    assert db[HISTORY].count_documents({}) == 0                      # the migrations come after the structure
    sink.close()


def test_a_migration_that_fails_is_not_recorded_and_the_earlier_one_is(server):
    kind, url, name, db = server
    db["users"].insert_one({"email": "a@example.com", "version": "one"})     # $inc refuses a string
    sink = _sink(url, name)
    with pytest.raises(SchemaSyncError, match="ran 1 of 2 migrations; failed at 0002_count_up"):
        _sync(sink, _data())
    states = {r["_id"]: r["state"] for r in db[HISTORY].find({})}
    if kind == "replica-set":
        assert states == {"0001_backfill_phone": "applied"}          # the transaction left no trace of 0002
    else:
        assert states == {"0001_backfill_phone": "applied", "0002_count_up": "started"}
        db["users"].update_one({}, {"$set": {"version": 1}})
        with pytest.raises(SchemaSyncError, match="0002_count_up was interrupted"):
            _sync(sink, _data())
    sink.close()


def test_a_server_that_is_not_there_is_something_passing(server):
    _kind, _url, name, _db = server
    sink = MongoSchemaSink(
        settings=Settings.of("mongo", update_strategy="STRATEGY_SCHEMA", endpoint="mongodb://127.0.0.1:1",
                             connect_timeout_ms=300),
        rule_config={"destination_template": name})
    with pytest.raises(Exception) as failure:
        _sync(sink, _data())
    assert push_attempts.is_passing(failure.value) is True
    sink.close()
