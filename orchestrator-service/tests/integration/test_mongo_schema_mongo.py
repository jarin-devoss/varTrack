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
    schema: db/users.cue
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


USERS_CUE = """
// one document of the users collection
email!: string & =~"^[^@]+@[^@]+$"
tags?:  [...string] | null
age?:   int & >=0 & <=150
role?:  "admin" | "member"
created_at?: string @bson(date)
address?: {
	city!: string
	zip?:  string
}
"""


@pytest.fixture()
def repository(monkeypatch, tmp_path):
    """The schema repository the sink reads db/users.cue from, and vartrack-bundle to convert it."""
    import shutil

    from app.schema_registry import manager

    if not shutil.which("vartrack-bundle") and not os.environ.get("VARTRACK_BUNDLE_BINARY"):
        pytest.skip("vartrack-bundle is not installed")
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "users.cue").write_text(USERS_CUE, encoding="utf-8")
    monkeypatch.setattr(manager, "get_schema_manager", lambda: type("M", (), {"tenant_schema_root": lambda *_: tmp_path})())
    return tmp_path / "db" / "users.cue"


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
    rule = {"platform": "gh", "datasource": "mongo", "update_strategy": "STRATEGY_SCHEMA",
            "destination_template": database, "prune": prune}
    return MongoSchemaSink(settings=Settings.of("mongo", endpoint=url),
                           rule_config=rule)


def _data():
    return yaml.safe_load(SCHEMA)


def _sync(sink, data, commit="a" * 40):
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="mongo",
                      env="production", repo="acme/shop", branch="main", commit_sha=commit, file_path=FILE)


def test_create_then_nothing_then_reads_back_as_the_file(server, repository):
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


def test_a_dropped_index_is_drift_and_the_next_sync_puts_it_back(server, repository):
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


def test_a_changed_index_needs_force_and_a_changed_validator_does_not(server, repository):
    _kind, url, name, db = server
    sink = _sink(url, name)
    data = _data()
    _sync(sink, data)

    repository.write_text(USERS_CUE + "phone!: string\n", encoding="utf-8")
    sink._converted.clear()
    assert _sync(sink, data)["note"] == "change the validator of users from db/users.cue"

    data["collections"]["users"]["indexes"]["email_1"]["unique"] = False
    with pytest.raises(SchemaSyncError, match="force: true"):
        _sync(sink, data)
    assert db["users"].index_information()["email_1"]["unique"] is True

    data["collections"]["users"]["indexes"]["email_1"]["force"] = True
    assert _sync(sink, data)["note"] == "rebuild index users.email_1 (force)"
    assert "unique" not in db["users"].index_information()["email_1"]
    assert _sync(sink, data)["note"] == ""
    sink.close()


def test_prune_drops_what_the_file_does_not_name(server, repository):
    _kind, url, name, db = server
    sink = _sink(url, name, prune=True)
    data = _data()
    _sync(sink, data)
    db["users"].create_index([("by_hand", 1)], name="by_hand")
    assert _sync(sink, data)["note"] == "drop index users.by_hand"
    assert "by_hand" not in db["users"].index_information()
    sink.close()


def test_an_index_that_cannot_be_built_takes_the_others_back(server, repository, monkeypatch):
    _kind, url, name, db = server
    db["users"].insert_many([{"email": "same@example.com"}, {"email": "same@example.com"}])
    sink = _sink(url, name)
    # The count said nothing repeated; a document written after it did.
    monkeypatch.setattr(MongoSchemaSink, "_repeats", staticmethod(lambda *_args: ("", None)))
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


def _unique(field, **options):
    return {"keys": [{"field": field, "order": 1}], "unique": True, **options}


def _only_users(sink, indexes):
    data = _data()
    data["collections"]["users"]["indexes"] = indexes
    return data


def test_a_unique_index_over_documents_that_repeat_is_refused_before_anything_is_made(server, repository):
    _kind, url, name, db = server
    db["users"].insert_many([{"email": "same@example.com"}, {"email": "same@example.com"}, {"email": "other@example.com"}])
    sink = _sink(url, name)
    data = _only_users(sink, {"seen_1": {"keys": [{"field": "seen_at", "order": 1}]}, "email_1": _unique("email")})
    plan = sink.plan(data, "production", FILE)
    assert plan["problems"] == ["collection users: index email_1 is unique, and 1 value repeats, in 2 documents: "
                                "remove the repeats, or drop unique from the index"]
    assert "same@" not in str(plan) and "other@" not in str(plan)                                  # counts, never values
    with pytest.raises(SchemaSyncError, match="1 value repeats, in 2 documents"):
        _sync(sink, data)
    assert list(db["users"].index_information()) == ["_id_"]         # not even the index before it
    db["users"].delete_one({"email": "same@example.com"})
    assert "create index users.email_1" in _sync(sink, data)["note"]
    sink.close()


def test_documents_without_the_field_repeat_unless_the_index_is_sparse_and_an_array_repeats_nothing(server, repository):
    _kind, url, name, db = server
    db["users"].insert_many([{"name": "a"}, {"name": "b"}, {"name": "c", "tags": ["x", "x"], "address": {"city": "q"}}])
    sink = _sink(url, name)
    plan = sink.plan(_only_users(sink, {"phone_1": _unique("phone")}), "production", FILE)
    assert plan["problems"] == ["collection users: index phone_1 is unique, and 1 value repeats, in 3 documents "
                                "(one of them is a missing phone): remove the repeats, or drop unique from the index"]
    sparse = sink.plan(_only_users(sink, {"phone_1": _unique("phone", sparse=True)}), "production", FILE)
    assert sparse["problems"] == [] and "create index users.phone_1: no value repeats" in sparse["plan"]
    arrays = sink.plan(_only_users(sink, {"tags_1": _unique("tags", sparse=True),
                                          "city_1": _unique("address.city", sparse=True)}), "production", FILE)
    assert arrays["problems"] == []
    assert "create index users.tags_1: no value repeats" in arrays["plan"]
    sink.close()


def test_a_value_inside_arrays_counts_once_per_document_however_often_one_array_repeats_it(server, repository):
    _kind, url, name, db = server
    db["users"].insert_many([{"tags": ["a", "a", "b"]}, {"tags": ["a"]}, {"tags": ["c", "c"]}])
    sink = _sink(url, name)
    plan = sink.plan(_only_users(sink, {"tags_1": _unique("tags", sparse=True)}), "production", FILE)
    assert plan["problems"] == ["collection users: index tags_1 is unique, and 1 value repeats, in 2 documents: "
                                "remove the repeats, or drop unique from the index"]
    sink.close()


def test_a_migration_that_fails_is_not_recorded_and_the_earlier_one_is(server, repository):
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


def test_a_server_that_is_not_there_is_something_passing(server, repository):
    _kind, _url, name, _db = server
    sink = MongoSchemaSink(
        settings=Settings.of("mongo", endpoint="mongodb://127.0.0.1:1", connect_timeout_ms=300),
        rule_config={"update_strategy": "STRATEGY_SCHEMA", "destination_template": name})
    with pytest.raises(Exception) as failure:
        _sync(sink, _data())
    assert push_attempts.is_passing(failure.value) is True
    sink.close()


def test_the_documents_a_validator_would_fail_are_counted_and_the_action_decides_what_it_does(server, repository):
    _kind, url, name, db = server
    good = [{"email": "a@example.com", "age": 30, "role": "admin"}, {"email": "b@example.com"}]
    bad = [{"name": "no email"}, {"email": "c@example.com", "age": "thirty"}, {"email": "c@example.com", "age": 200},
           {"email": "d@example.com", "role": "owner"}, {"email": "e@example.com", "created_at": "2020-01-01"},
           {"email": "f@example.com", "address": {"zip": "1"}}]
    db["users"].insert_many(good + bad)
    sink = _sink(url, name)
    data = {"collections": {"users": {"schema": "db/users.cue", "validation_action": "warn"}}}
    # The collection was there before the file: the validator is counted over the eight documents.
    result = _sync(sink, data)
    assert result["note"] == "change the validator of users from db/users.cue: 6 of about 8 documents fail it"
    db["users"].insert_one({"name": "no email, and warn lets it in"})
    data["collections"]["users"]["validation_action"] = "error"
    assert _sync(sink, data)["note"].startswith("change the validator of users from db/users.cue: 7 of about 9")

    with pytest.raises(real_pymongo.errors.WriteError):
        db["users"].insert_one({"name": "no email"})
    with pytest.raises(real_pymongo.errors.WriteError):
        db["users"].insert_one({"email": "g@example.com", "age": "5"})
    db["users"].insert_one({"email": "ok@example.com", "age": 5})
    sink.close()


def test_a_validator_changed_by_hand_is_drift_until_the_next_sync(server, repository):
    _kind, url, name, db = server
    sink = _sink(url, name)
    data = {"collections": {"users": {"schema": "db/users.cue"}}}
    _sync(sink, data)
    flat = transformer._flatten(data)
    assert sink.read_values(flat, "mongo", "production") == flat
    db.command("collMod", "users", validator={"$jsonSchema": {"bsonType": "object", "title": "db/users.cue"}})
    live = sink.read_values(flat, "mongo", "production")
    assert live["collections.users.schema"] == "db/users.cue (the validator installed differs from it)"
    assert "change the validator of users from db/users.cue" in _sync(sink, data)["note"]
    assert sink.read_values(flat, "mongo", "production") == flat
    sink.close()


def test_an_index_made_by_hand_is_named_and_the_next_sync_keeps_it_without_prune(server, repository):
    _kind, url, name, db = server
    sink = _sink(url, name)
    data = _data()
    _sync(sink, data)
    keys = list(transformer._flatten(data))
    assert sink.unmanaged("production", keys) == []
    db["users"].create_index([("nickname", 1)], name="nickname_1")
    assert sink.unmanaged("production", keys) == [("users.nickname_1", "index is in the database and not in the file")]
    sink.close()


def test_an_index_with_the_files_keys_under_another_name_is_refused_with_the_name_to_use(server, repository):
    _kind, url, name, db = server
    db.create_collection("users")
    db["users"].create_index([("email", 1)], name="email_unique", unique=True)
    sink = _sink(url, name)
    with pytest.raises(Exception, match="users already has these keys as email_unique: use that name in the file"):
        _sync(sink, _data())
    assert list(db["users"].index_information()) == ["_id_", "email_unique"]
    sink.close()


def test_a_database_says_what_it_holds_and_a_second_one_differs_by_a_hand_made_index(server, repository):
    from app.pipeline import environment_compare as compare

    _kind, url, name, db = server
    other = f"{name}_b"
    sink, sibling = _sink(url, name), _sink(url, other)
    data = _data()
    _sync(sink, data)
    _sync(sibling, data)
    try:
        assert compare.report("a", sink.contents("production"), "b", sibling.contents("production"))["same"] is True
        db["users"].create_index([("nickname", 1)], name="nickname_1")
        held = sink.contents("production")
        assert held["migration 0001_backfill_phone"].startswith("sha256 ")
        assert held["index users.nickname_1"] == "nickname:1"
        assert "unique" in held["index users.email_1"] and f"collection {HISTORY}" not in held
        said = [d["message"] for d in compare.differences("a", held, "b", sibling.contents("production"))]
        assert said == ["index users.nickname_1 is in a and not in b"]
    finally:
        sink.close()
        sibling.close()
        db.client.drop_database(other)
