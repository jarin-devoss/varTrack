"""
The MongoDB schema sink (STRATEGY_SCHEMA), against a database kept in memory: what a sync creates, changes, rebuilds,
runs and drops, and what it takes back. tests/integration/test_mongo_schema_mongo.py runs the same against MongoDB.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from app import config_validator
from app.pipeline import datasource_settings, push_attempts, transformer
from app.pipeline.stage_sync import place_of
from app.pipeline.sinks import create_sink
from app.pipeline.sinks.base import Unreadable
from app.pipeline.sinks.mongo import MongoSink
from app.pipeline.sinks.mongo_schema import (
    HISTORY, DataMigrationsAreNotUndone, MongoSchemaSink, SchemaFileError, SchemaSyncError, database_of, parse,
)
from app.pipeline.sinks.settings import Settings
from app.ui import views

FILE = "db/schema.yaml"

# What vartrack-bundle prints for db/users.cue: the sink asks for it once, by path.
USERS = {"bsonType": "object", "required": ["email"], "properties": {"email": {"bsonType": "string"}}}

SCHEMA = """
collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], unique: true}
      seen_1: {keys: [{field: seen_at, order: -1}], expire_after_seconds: 3600}
    schema: db/users.cue
migrations:
  "0001_backfill_phone":
    collection: users
    filter: {phone: {$exists: false}}
    update: {$set: {phone: null}}
"""


class FakeCollection:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.indexes: dict = {}
        self.docs: dict = {}
        self.total = 0                                   # documents that were there before the file
        self.failing = 0                                 # of which this many fail a validator
        self.counted: list = []
        self.repeating: object = []                      # what the repeats aggregate returns, or the error it raises
        self.aggregated: list = []

    def estimated_document_count(self):
        return self.total

    def aggregate(self, pipeline, maxTimeMS, allowDiskUse):
        self.aggregated.append((pipeline, maxTimeMS, allowDiskUse))
        if isinstance(self.repeating, Exception):
            raise self.repeating
        return iter(self.repeating)

    def count_documents(self, query, maxTimeMS):
        self.counted.append((query, maxTimeMS))
        if isinstance(self.failing, Exception):
            raise self.failing
        return self.failing

    def index_information(self):
        return {"_id_": {"key": [("_id", 1)], "v": 2}, **self.indexes}

    def create_index(self, keys, name, **options):
        self.db.check("create_index", name)
        self.db.log.append(("create_index", self.name, name))
        self.indexes[name] = {"key": list(keys), "v": 2, **options}
        self.db.validators.setdefault(self.name, {})

    def drop_index(self, name):
        self.db.check("drop_index", name)
        self.db.log.append(("drop_index", self.name, name))
        del self.indexes[name]

    def find(self, _query):
        return [dict(doc) for doc in self.docs.values()]

    def insert_one(self, doc, session=None):
        assert doc["_id"] not in self.docs, "duplicate key"
        self.docs[doc["_id"]] = dict(doc)

    def replace_one(self, query, doc):
        self.docs[query["_id"]] = dict(doc)

    def update_many(self, selection, update, session=None):
        self.db.check("update_many", self.name)
        self.db.log.append(("update_many", self.name, update, session is not None))
        return SimpleNamespace(matched_count=2, modified_count=2)


class FakeDB:
    def __init__(self):
        self.collections: dict = {}
        self.validators: dict = {}                      # a collection exists when it is here
        self.actions: dict = {}                         # {collection: validationAction}
        self.log: list = []
        self.fail: dict = {}                            # {(operation, name): exception}

    def check(self, operation, name):
        if (operation, name) in self.fail:
            raise self.fail[(operation, name)]

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection(self, name))

    def create_collection(self, name, validator=None, validationAction=None):
        self.check("create_collection", name)
        self.log.append(("create_collection", name))
        self.validators[name] = validator or {}
        if validationAction:
            self.actions[name] = validationAction

    def command(self, what, name, validator, validationAction):
        assert what == "collMod"
        self.check("collMod", name)
        self.log.append(("collMod", name, validator, validationAction))
        self.validators[name] = validator
        self.actions[name] = validationAction

    def list_collections(self, filter=None):
        wanted = filter["name"]["$in"] if filter else list(self.validators)
        return [{"name": n, "options": ({"validator": v, "validationAction": self.actions.get(n, "error")} if v else {})}
                for n, v in self.validators.items() if n in wanted]


class FakeClient:
    def __init__(self, replica_set=True):
        self.databases: dict = {}
        self.admin = SimpleNamespace(command=lambda _name: {"setName": "rs0"} if replica_set else {})
        self.transactions = 0

    def __getitem__(self, name):
        return self.databases.setdefault(name, FakeDB())

    def start_session(self):
        client = self

        class Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def with_transaction(self, callback):
                client.transactions += 1
                callback(self)

        return Session()

    def close(self):
        pass


# What pymongo raises when the server refuses a command (code 85: an index that conflicts): the answer is about the
# user's own file, so a person is shown it.
_STATEMENT_ERROR = type("OperationFailure", (Exception,), {"__module__": "pymongo.errors", "code": 85})


def _sink(client=None, *, prune=None, template="shop_{env}"):
    rule = {"platform": "gh", "datasource": "mongo", "destination_template": template,
            "update_strategy": "STRATEGY_SCHEMA"}
    if prune is not None:
        rule["prune"] = prune
    sink = MongoSchemaSink(settings=Settings.of("mongo", database="fallback"),
                           rule_config=rule)
    sink._client = client or FakeClient()
    sink._converted["db/users.cue"] = dict(USERS)
    return sink


def _data(text=SCHEMA):
    return yaml.safe_load(text)


def _sync(sink, data=None, file_path=FILE, env="production"):
    data = _data() if data is None else data
    return sink.write(flat_data=transformer._flatten(data), data=data, sync_mode=None, datasource="mongo", env=env,
                      repo="acme/shop", branch="main", commit_sha="a" * 40, file_path=file_path)


def _db(sink, env="production"):
    return sink._client[f"shop_{env}"]


# ── The first sync, and the same one again ────────────────────────────────────

def test_the_first_sync_creates_the_collection_its_indexes_and_runs_the_migration():
    sink = _sink()
    result = _sync(sink)
    db = _db(sink)
    assert db.validators["users"] == {"$jsonSchema": {**USERS, "title": "db/users.cue"}}
    assert db["users"].indexes["email_1"] == {"key": [("email", 1)], "v": 2, "unique": True}
    assert db["users"].indexes["seen_1"] == {"key": [("seen_at", -1)], "v": 2, "expireAfterSeconds": 3600}
    record = db[HISTORY].docs["0001_backfill_phone"]
    assert (record["state"], record["file"], record["commit"], record["modified"]) == ("applied", FILE, "a" * 40, 2)
    assert result["written"] == 4                                    # the collection, two indexes, the migration
    assert "create collection users from db/users.cue" in result["note"] and "run migration 0001_backfill_phone" in result["note"]


def test_the_same_commit_again_changes_nothing():
    sink = _sink()
    _sync(sink)
    db = _db(sink)
    db.log.clear()
    result = _sync(sink)
    assert db.log == []
    assert (result["written"], result["note"]) == (0, "")
    assert result["unchanged"] == 4                                  # the validator, two indexes, the migration


def test_each_environment_has_its_own_database():
    sink = _sink()
    _sync(sink, env="production")
    _sync(sink, env="release/1.0")
    assert set(sink._client.databases) == {"shop_production", "shop_release_1_0"}
    assert database_of({"database": "fallback"}, {}, "default", "production") == "fallback"


def test_mongos_own_databases_are_refused():
    with pytest.raises(SchemaSyncError, match="admin is MongoDB's own database"):
        _sync(_sink(template="admin"))


# ── Changes ───────────────────────────────────────────────────────────────────

def test_a_changed_schema_is_applied_with_collmod():
    sink = _sink()
    _sync(sink)
    sink._converted["db/users.cue"] = {**USERS, "required": ["email", "phone"]}
    result = _sync(sink)
    assert _db(sink).validators["users"]["$jsonSchema"]["required"] == ["email", "phone"]
    assert result["note"] == "change the validator of users from db/users.cue"


def test_the_validation_action_is_set_and_changed():
    sink = _sink()
    data = _data()
    data["collections"]["users"]["validation_action"] = "warn"
    _sync(sink, data)
    assert _db(sink).actions["users"] == "warn"
    data["collections"]["users"]["validation_action"] = "error"
    result = _sync(sink, data)
    assert _db(sink).actions["users"] == "error"
    assert result["note"] == "change the validator of users from db/users.cue"


def test_a_validator_that_is_installed_says_how_many_documents_it_would_fail():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total, users.failing = 3_100_000, 1_204
    sink._converted["db/users.cue"] = {**USERS, "required": ["email", "phone"]}
    result = _sync(sink)
    assert result["note"] == "change the validator of users from db/users.cue: 1,204 of about 3.1M documents fail it"
    query, milliseconds = users.counted[-1]
    assert query == {"$nor": [{"$jsonSchema": {**USERS, "required": ["email", "phone"], "title": "db/users.cue"}}]}
    assert milliseconds == 10_000


def test_a_count_that_takes_too_long_is_said_and_does_not_stop_the_sync():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total, users.failing = 500, TimeoutError("maxTimeMS")
    sink._converted["db/users.cue"] = {**USERS, "required": ["email", "phone"]}
    result = _sync(sink)
    assert "change the validator of users from db/users.cue: could not count in 10 s" in result["note"]
    assert _db(sink).validators["users"]["$jsonSchema"]["required"] == ["email", "phone"]


def test_a_collection_with_no_documents_has_nothing_to_count():
    sink = _sink()
    _sync(sink)
    sink._converted["db/users.cue"] = {**USERS, "required": ["email", "phone"]}
    assert _sync(sink)["note"] == "change the validator of users from db/users.cue"


def test_a_schema_that_cannot_be_a_validator_fails_the_file_and_leaves_the_old_validator():
    sink = _sink()
    _sync(sink)
    del sink._converted["db/users.cue"]
    sink._convert = lambda path: (_ for _ in ()).throw(
        SchemaFileError("db/users.cue: field total (price * qty) cannot be a MongoDB validator"))
    with pytest.raises(SchemaSyncError, match=r"collection users: db/users.cue: field total \(price \* qty\) cannot be"):
        _sync(sink)
    assert _db(sink).validators["users"]["$jsonSchema"]["required"] == ["email"]


def test_a_changed_index_fails_the_file_and_nothing_runs():
    sink = _sink()
    _sync(sink)
    db = _db(sink)
    db.log.clear()
    data = _data()
    data["collections"]["users"]["indexes"]["email_1"]["unique"] = False
    data["collections"]["orders"] = {"indexes": {"at_1": {"keys": [{"field": "at", "order": 1}]}}}
    with pytest.raises(SchemaSyncError, match=r"index users\.email_1 differs .*\(unique\).*force: true"):
        _sync(sink, data)
    assert db.log == []


def test_force_on_the_index_rebuilds_it():
    sink = _sink()
    _sync(sink)
    db = _db(sink)
    data = _data()
    data["collections"]["users"]["indexes"]["email_1"] = {
        "keys": [{"field": "email", "order": 1}], "unique": False, "force": True}
    result = _sync(sink, data)
    assert db["users"].indexes["email_1"] == {"key": [("email", 1)], "v": 2}
    assert result["note"] == "rebuild index users.email_1 (force)"
    db.log.clear()
    _sync(sink, data)                                               # force does not rebuild what already matches
    assert db.log == []


def test_a_rebuild_that_fails_leaves_the_index_it_had():
    sink = _sink()
    _sync(sink)
    db = _db(sink)
    before = dict(db["users"].indexes["email_1"])
    data = _data()
    data["collections"]["users"]["indexes"]["email_1"] = {"keys": [{"field": "other", "order": 1}], "force": True}

    original = db["users"].create_index

    def create_index(keys, name, **options):
        if keys == [("other", 1)]:
            raise _STATEMENT_ERROR("cannot build")
        original(keys, name, **options)

    db["users"].create_index = create_index
    with pytest.raises(SchemaSyncError, match="cannot build"):
        _sync(sink, data)
    assert db["users"].indexes["email_1"] == before


def test_an_index_the_file_does_not_name_stays_without_prune():
    sink = _sink()
    _sync(sink)
    db = _db(sink)
    db["users"].indexes["by_hand"] = {"key": [("x", 1)], "v": 2}
    result = _sync(sink)
    assert "by_hand" in db["users"].indexes
    assert result["note"] == "index users.by_hand is in the database and not in the file"


def test_an_index_with_the_files_keys_under_another_name_is_named_before_anything_is_created():
    sink = _sink()
    db = _db(sink)
    db.create_collection("users")
    db["users"].indexes["email_unique"] = {"key": [("email", 1)], "v": 2, "unique": True}
    with pytest.raises(SchemaSyncError, match="users already has these keys as email_unique: use that name in the file"):
        _sync(sink)
    assert list(db["users"].indexes) == ["email_unique"]            # nothing was created, nothing run
    assert sink.plan(_data(), "production", FILE)["problems"] == [
        "users already has these keys as email_unique: use that name in the file"]


def test_an_index_that_has_the_files_name_is_in_place_and_one_with_other_keys_is_not_confused_with_it():
    sink = _sink()
    db = _db(sink)
    db.create_collection("users")
    db["users"].indexes["email_1"] = {"key": [("email", 1)], "v": 2, "unique": True}
    db["users"].indexes["other"] = {"key": [("x", 1)], "v": 2}
    result = _sync(sink)
    assert "create index users.email_1" not in result["note"] and "create index users.seen_1" in result["note"]


def test_prune_drops_indexes_the_file_does_not_name_but_not_protected_ones():
    sink = _sink(prune={"enabled": True, "protection": ["users.keep_*"]})
    _sync(sink)
    db = _db(sink)
    db["users"].indexes["by_hand"] = {"key": [("x", 1)], "v": 2}
    db["users"].indexes["keep_me"] = {"key": [("y", 1)], "v": 2}
    result = _sync(sink)
    assert set(db["users"].indexes) == {"email_1", "seen_1", "keep_me"}
    assert "drop index users.by_hand" in result["note"]


# ── Migrations ────────────────────────────────────────────────────────────────

def test_an_edited_migration_fails_the_file():
    sink = _sink()
    _sync(sink)
    data = _data()
    data["migrations"]["0001_backfill_phone"]["update"] = {"$set": {"phone": "none"}}
    with pytest.raises(SchemaSyncError, match="applied migration 0001_backfill_phone was edited"):
        _sync(sink, data)


def test_migrations_run_in_the_order_of_their_names_and_a_removed_one_is_reported():
    sink = _sink()
    data = {"migrations": {
        "0002_b": {"collection": "users", "filter": {}, "update": {"$set": {"b": 1}}},
        "0001_a": {"collection": "users", "filter": {}, "update": {"$set": {"a": 1}}}}}
    _sync(sink, data)
    updates = [entry[2] for entry in _db(sink).log if entry[0] == "update_many"]
    assert updates == [{"$set": {"a": 1}}, {"$set": {"b": 1}}]
    del data["migrations"]["0001_a"]
    result = _sync(sink, data)
    assert result["note"] == "migration 0001_a was removed from Git, and stays applied"


def test_inc_runs_in_a_transaction_on_a_replica_set_and_set_needs_none():
    sink = _sink()
    _sync(sink, {"migrations": {"0001_a": {"collection": "c", "filter": {}, "update": {"$inc": {"v": 1}}},
                                "0002_b": {"collection": "c", "filter": {}, "update": {"$set": {"b": 1}}}}})
    assert sink._client.transactions == 1
    assert [entry[3] for entry in _db(sink).log if entry[0] == "update_many"] == [True, False]


def test_inc_without_transactions_is_recorded_as_started_and_never_run_twice():
    sink = _sink(FakeClient(replica_set=False))
    data = {"migrations": {"0001_a": {"collection": "c", "filter": {}, "update": {"$inc": {"v": 1}}}}}
    _db(sink).fail[("update_many", "c")] = OSError("connection reset")
    with pytest.raises(SchemaSyncError):
        _sync(sink, data)
    assert _db(sink)[HISTORY].docs["0001_a"]["state"] == "started"
    _db(sink).fail.clear()
    with pytest.raises(SchemaSyncError, match="0001_a was interrupted"):
        _sync(sink, data)
    assert [e for e in _db(sink).log if e[0] == "update_many"] == []


def test_a_failing_migration_takes_back_the_structure_and_says_where_it_stopped():
    sink = _sink()
    data = _data()
    data["migrations"]["0002_more"] = {"collection": "users", "filter": {}, "update": {"$set": {"a": 1}}}
    db = _db(sink)
    original = db["users"].update_many

    def update_many(selection, update, session=None):
        if update == {"$set": {"a": 1}}:
            raise _STATEMENT_ERROR("boom")
        return original(selection, update, session)

    db["users"].update_many = update_many
    with pytest.raises(SchemaSyncError) as failure:
        _sync(sink, data)
    said = str(failure.value)
    assert "boom (ran 1 of 2 migrations; failed at 0002_more)" in said
    assert "taken back" in said and "create index users.email_1" in said
    assert db["users"].indexes == {}                                  # the collection stays: none is ever dropped
    assert db.validators["users"] == {}
    assert list(db[HISTORY].docs) == ["0001_backfill_phone"]          # what ran stays recorded


@pytest.mark.parametrize("error, passing", [
    (type("ServerSelectionTimeoutError", (Exception,), {})("no primary"), True),
    (type("AutoReconnect", (Exception,), {})("reset"), True),
    (type("OperationFailure", (Exception,), {})("Index already exists with different name"), False),
    (type("DuplicateKeyError", (Exception,), {})("E11000"), False),
])
def test_a_driver_error_is_retried_only_when_the_server_was_not_reached(error, passing):
    sink = _sink()
    _db(sink).fail[("create_index", "email_1")] = error
    with pytest.raises(SchemaSyncError) as failure:
        _sync(sink)
    assert push_attempts.is_passing(failure.value) is passing


# ── A later file of the same sync failed ──────────────────────────────────────

def test_restore_takes_back_the_structure_of_a_file():
    sink = _sink(prune=True)
    _db(sink).create_collection("users")
    _db(sink)["users"].indexes["by_hand"] = {"key": [("x", 1)], "v": 2, "sparse": True}
    data = _data()
    del data["migrations"]
    _sync(sink, data)
    sink.restore_file_data("mongo", "production", FILE, sink.snapshot_file_data("mongo", "production", FILE))
    assert _db(sink)["users"].indexes == {"by_hand": {"key": [("x", 1)], "v": 2, "sparse": True}}
    assert _db(sink).validators["users"] == {}


def test_restore_says_that_migrations_stay_applied():
    sink = _sink()
    _sync(sink)
    with pytest.raises(DataMigrationsAreNotUndone, match="0001_backfill_phone stay applied"):
        sink.restore_file_data("mongo", "production", FILE, [])
    assert _db(sink)["users"].indexes == {}


# ── Drift ─────────────────────────────────────────────────────────────────────

def test_a_database_that_holds_the_file_reads_back_as_the_file():
    sink = _sink()
    data = _data()
    _sync(sink, data)
    flat = transformer._flatten(data)
    assert sink.read_values(flat, "mongo", "production") == flat


def test_a_dropped_index_and_a_changed_validator_read_as_drift():
    sink = _sink()
    data = _data()
    _sync(sink, data)
    db = _db(sink)
    del db["users"].indexes["email_1"]
    sink._converted["db/users.cue"] = {**USERS, "required": ["name"]}
    flat = transformer._flatten(data)
    live = sink.read_values(flat, "mongo", "production")
    assert "collections.users.indexes.email_1.unique" not in live
    assert live["collections.users.schema"] == "db/users.cue (the validator installed differs from it)"
    assert live["collections.users.indexes.seen_1.keys.0.field"] == "seen_at"


def test_an_index_made_by_hand_in_a_collection_the_file_names_is_unmanaged():
    sink = _sink()
    data = _data()
    _sync(sink, data)
    keys = list(transformer._flatten(data))
    assert sink.unmanaged("production", keys) == []
    _db(sink)["users"].indexes["email_unique"] = dict(_db(sink)["users"].indexes["email_1"])
    assert sink.unmanaged("production", keys) == [
        ("users.email_unique", "index is in the database and not in the file")]


def test_a_collection_the_file_does_not_name_is_not_looked_at():
    sink = _sink()
    _sync(sink)
    assert sink.unmanaged("production", ["migrations.0001_a.spec"]) == []
    assert sink.unmanaged("production") == []


def test_force_is_not_compared_with_the_database():
    sink = _sink()
    data = _data()
    data["collections"]["users"]["indexes"]["email_1"]["force"] = True
    _sync(sink, data)
    live = sink.read_values(transformer._flatten(data), "mongo", "production")
    assert isinstance(live["collections.users.indexes.email_1.force"], Unreadable)


def test_a_database_that_cannot_be_read_is_an_error_to_the_drift_check():
    sink = _sink()
    sink.strict_reads = True
    _db(sink).list_collections = lambda filter: (_ for _ in ()).throw(OSError("down"))
    with pytest.raises(OSError):
        sink.read_values(["collections.users.schema"], "mongo", "production")


# ── The dry run ───────────────────────────────────────────────────────────────

def test_the_plan_says_what_a_sync_would_do_and_changes_nothing():
    sink = _sink()
    planned = sink.plan(_data(), "production", FILE)
    assert planned["plan"] == ["create collection users from db/users.cue", "create index users.email_1", "create index users.seen_1",
                               "run migration 0001_backfill_phone on users"]
    assert planned["problems"] == [] and _db(sink).log == [] and _db(sink)[HISTORY].docs == {}


# ── The file ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("data, says", [
    ({"collection": {}}, "unknown key collection"),
    ({"collections": {"users": {"index": {}}}}, "unknown key index"),
    ({"collections": {"users": {"indexes": {"_id_": {}}}}}, "MongoDB's own index"),
    ({"collections": {"users": {"indexes": {"a": {"keys": []}}}}}, "keys must be a list"),
    ({"collections": {"users": {"indexes": {"a": {"keys": [{"field": "a", "order": 2}]}}}}}, "order of 1 or -1"),
    ({"collections": {"users": {"indexes": {"a": {"keys": [{"field": "a", "order": 1}], "uniqe": True}}}}},
     "unknown key uniqe"),
    ({"collections": {"a.b": {}}}, "is not a name"),
    ({"collections": {"system.users": {}}}, "is not a name"),
    ({"collections": {"users": {"validator": {"required": ["email"]}}}}, "unknown key validator"),
    ({"collections": {"users": {"schema": "../secrets.cue"}}}, r"has a \"\.\.\" segment"),
    ({"collections": {"users": {"schema": "db/../../x.cue"}}}, r"has a \"\.\.\" segment"),
    ({"collections": {"users": {"schema": "/etc/x.cue"}}}, "absolute path"),
    ({"collections": {"users": {"schema": "db/users.json"}}}, "does not end in"),
    ({"collections": {"users": {"schema": "db\\users.cue"}}}, "backslash"),
    ({"collections": {"users": {"schema": "none"}}}, "must name a schema"),
    ({"collections": {"users": {"schema": 5}}}, "must be a path to a CUE schema"),
    ({"collections": {"users": {"schema": "db/users.cue", "validation_action": "warning"}}},
     "validation_action must be warn or error"),
    ({"collections": {"users": {"validation_action": "warn"}}}, "validation_action needs a schema"),
    ({"collections": {HISTORY: {}}}, "not a collection a file may change"),
    ({"migrations": {"0001_a": {"collection": HISTORY, "filter": {}, "update": {"$set": {"a": 1}}}}},
     "not a collection a file may change"),
    ({"migrations": {"0001_a": {"collection": "c", "update": {"$set": {"a": 1}}}}}, "filter is required"),
    ({"migrations": {"0001_a": {"collection": "c", "filter": {}, "update": {"$push": {"a": 1}}}}},
     "unknown key \\$push"),
    ({"migrations": {"0001_a": {"collection": "c", "filter": {"$where": "1"}, "update": {"$set": {"a": 1}}}}},
     "runs JavaScript"),
    ({"migrations": {"0001_a": {"collection": "c", "filter": {"$or": [{"$expr": {"$function": {}}}]},
                                "update": {"$set": {"a": 1}}}}}, "runs JavaScript"),
])
def test_a_file_the_sink_would_have_to_guess_about_is_refused(data, says):
    with pytest.raises(SchemaFileError, match=says):
        parse(data)


def test_a_secret_field_is_refused():
    sink = _sink()
    flat = transformer._flatten(_data())
    with pytest.raises(SchemaFileError, match="holds no @secret value"):
        sink.write(flat_data=flat, data=_data(), sync_mode=None, datasource="mongo", env="production", repo="r",
                   branch="main", commit_sha="a" * 40, file_path=FILE,
                   secret_fields=["migrations.0001_backfill_phone.collection"])


@pytest.mark.parametrize("strategy, cls", [("STRATEGY_SCHEMA", MongoSchemaSink), ("STRATEGY_DOCUMENT", MongoSink)])
def test_the_rules_strategy_picks_the_sink(monkeypatch, strategy, cls):
    bundle = {"datasources": [{"mongo": {"endpoint": "mongodb://h:27017", "collection": "c"}}]}
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: bundle)
    rule = {"datasource": "mongo", "update_strategy": strategy}
    assert type(create_sink(datasource="mongo", rule_config=rule, tenant_id="default")) is cls


# ── What the rest of varTrack says about such a rule ──────────────────────────

SCHEMA_BUNDLE = {"datasources": [{"mongo": {"endpoint": "mongodb://h:27017"}}]}
RULE = {"platform": "gh", "datasource": "mongo", "destination_template": "shop_{env}", "prune": True,
        "update_strategy": "STRATEGY_SCHEMA"}


def test_the_target_of_a_schema_rule_is_a_database(monkeypatch):
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: SCHEMA_BUNDLE)
    assert place_of("mongo", RULE, "default", "release/1.0").endswith("shop_release_1_0")


def test_prune_on_a_schema_rule_is_not_called_useless(monkeypatch):
    monkeypatch.setattr(datasource_settings, "_bundle", lambda: SCHEMA_BUNDLE)
    result = config_validator.Result()
    config_validator._prune_without_effect(RULE, "mongo", "rule 0", result)
    assert result.warnings == []


def test_the_dry_run_report_lists_the_steps_and_why_a_sync_would_fail(monkeypatch):
    client = FakeClient()

    def made(**_kwargs):
        sink = _sink(client)
        sink.close = lambda: None
        return sink

    monkeypatch.setattr("app.pipeline.sinks.create_sink", made)
    _sync(_sink(client))
    data = _data()
    data["collections"]["users"]["indexes"]["email_1"]["unique"] = False
    data["collections"]["orders"] = {}
    report = views.schema_plan(RULE, "default", "production", data, FILE)
    assert report["addedCount"] == 2
    assert report["added"][0] == "create collection orders"
    assert report["added"][1].startswith("would fail: index users.email_1 differs")
    assert (report["changedCount"], report["unchanged"]) == (0, 3)


# ── The schema, read from the schema repository and converted ────────────────────────────────────────────────────

def _repository(monkeypatch, tmp_path, text="email!: string\nage?: int & >=0\n"):
    import shutil

    from app.schema_registry import manager

    if not shutil.which("vartrack-bundle") and not __import__("os").environ.get("VARTRACK_BUNDLE_BINARY"):
        pytest.skip("vartrack-bundle is not installed")
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "users.cue").write_text(text, encoding="utf-8")
    monkeypatch.setattr(manager, "get_schema_manager", lambda: SimpleNamespace(tenant_schema_root=lambda _t: tmp_path))


def test_the_sink_converts_the_schema_it_names(monkeypatch, tmp_path):
    _repository(monkeypatch, tmp_path)
    sink = _sink()
    sink._converted.clear()
    _sync(sink)
    assert _db(sink).validators["users"] == {"$jsonSchema": {
        "bsonType": "object", "required": ["email"], "title": "db/users.cue",
        "properties": {"email": {"bsonType": "string"}, "age": {"bsonType": ["int", "long"], "minimum": 0}}}}


def test_a_schema_with_no_equivalent_names_the_field(monkeypatch, tmp_path):
    _repository(monkeypatch, tmp_path, "price: int\nqty: int\ntotal!: price * qty\n")
    sink = _sink()
    sink._converted.clear()
    with pytest.raises(SchemaSyncError, match=r"collection users: db/users.cue: field total"):
        _sync(sink)


@pytest.mark.parametrize("path", ["../x.cue", "db/../../x.cue"])
def test_a_schema_outside_the_repository_is_not_read(monkeypatch, tmp_path, path):
    _repository(monkeypatch, tmp_path)
    (tmp_path.parent / "x.cue").write_text("a!: string\n", encoding="utf-8")
    sink = _sink()
    sink._converted.clear()
    with pytest.raises(SchemaFileError):
        sink._convert(path)


def test_a_schema_that_is_not_in_the_repository_is_said(monkeypatch, tmp_path):
    _repository(monkeypatch, tmp_path)
    sink = _sink()
    with pytest.raises(SchemaFileError, match="db/missing.cue is not in the schema repository"):
        sink._convert("db/missing.cue")


# ── Staging first: after ──────────────────────────────────────────────────────────────────────────────────

def _after_sink():
    sink = _sink()
    sink._rule = {**sink._rule, "branch_map": {"develop": "staging", "main": "production"},
                  "after": {"production": "staging"}}
    return sink


def test_production_waits_for_a_data_migration_staging_has_not_applied():
    sink = _after_sink()
    held = _sync(sink)
    assert held["written"] == 0
    assert held["waiting"] == "waiting for staging: migration 0001_backfill_phone is not applied there yet"
    assert "users" not in _db(sink).validators and _db(sink).log == []          # nothing was made in production
    _sync(sink, env="staging")
    assert "waiting" not in _sync(sink)
    assert _db(sink)[HISTORY].docs["0001_backfill_phone"]["state"] == "applied"


def test_a_data_migration_with_other_text_in_staging_holds_production_back_and_the_dry_run_says_so():
    sink = _after_sink()
    other = _data()
    other["migrations"]["0001_backfill_phone"]["update"] = {"$set": {"phone": "none"}}
    _sync(sink, other, env="staging")
    assert _sync(sink)["waiting"] == "waiting for staging: migration 0001_backfill_phone is not the same there"
    report = sink.plan(_data(), "production", FILE)
    assert report["waiting"].startswith("waiting for staging") and report["plan"][-1] == report["waiting"]
    assert "waiting" not in sink.plan(_data(), "staging", FILE)


# ── The history ──────────────────────────────────────────────────────────────────────────────────────────

def test_the_history_lists_the_data_migrations_newest_first_and_one_never_finished_before_them():
    from datetime import datetime, timezone

    sink = _sink()
    _sync(sink)
    history = _db(sink)[HISTORY]
    history.docs.clear()
    history.insert_one({"_id": "0001_old", "state": "applied", "applied_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                        "duration_ms": 12, "matched": 3, "modified": 2, "commit": "a" * 40, "file": FILE,
                        "sha256": "f" * 64, "collection": "users"})
    history.insert_one({"_id": "0002_new", "state": "applied", "applied_at": datetime(2026, 12, 2, tzinfo=timezone.utc),
                        "duration_ms": 7, "matched": 1, "modified": 1})
    history.insert_one({"_id": "0003_half", "state": "started", "commit": "b" * 40})
    found = sink.history("production")
    assert [(r["id"], r["how"], r["appliedAt"]) for r in found["rows"]] == [
        ("0003_half", "started", ""), ("0002_new", "ran", "2026-12-02T00:00:00Z"), ("0001_old", "ran", "2026-12-01T00:00:00Z")]
    old = found["rows"][2]
    assert (old["kind"], old["tookMs"], old["matched"], old["modified"], old["collection"], old["file"]) == (
        "data migration", 12, 3, 2, "users", FILE)
    assert found["total"] == 3 and found["shape"] is None
    assert [r["id"] for r in sink.history("production", 1)["rows"]] == ["0003_half"]


# ── Repeats under a unique index ───────────────────────────────────────────────────────────────────────────

def _unique_name():
    data = _data()
    data["collections"]["users"]["indexes"]["name_1"] = {"keys": [{"field": "name", "order": 1}], "unique": True}
    return data


def _planned(sink, data):
    return sink.plan(data, "production", FILE)


def test_a_unique_index_on_documents_that_do_not_repeat_is_made_and_the_plan_says_none_does():
    sink = _sink()
    _sync(sink)
    _db(sink)["users"].total = 40
    plan = _planned(sink, _unique_name())
    assert "create index users.name_1: no value repeats" in plan["plan"] and plan["problems"] == []
    pipeline, millis, disk = _db(sink)["users"].aggregated[0]
    assert millis == 10_000 and disk is True
    assert "create index users.name_1" in _sync(sink, _unique_name())["note"]


def test_a_unique_index_on_documents_that_repeat_stops_the_plan_before_any_step_and_says_counts_only():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total = 40
    users.repeating = [{"_id": None, "values": 3, "documents": 7, "missing": 0}]
    plan = _planned(sink, _unique_name())
    assert plan["problems"] == ["collection users: index name_1 is unique, and 3 values repeat, in 7 documents: "
                                "remove the repeats, or drop unique from the index"]
    assert not any("name_1" in step for step in plan["plan"])
    before = list(_db(sink).log)
    with pytest.raises(SchemaSyncError, match="3 values repeat, in 7 documents"):
        _sync(sink, _unique_name())
    assert _db(sink).log == before and "name_1" not in users.indexes         # nothing ran


def test_a_missing_field_that_repeats_is_named_and_one_value_reads_in_the_singular():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total = 40
    users.repeating = [{"_id": None, "values": 1, "documents": 2, "missing": 1}]
    assert _planned(sink, _unique_name())["problems"] == [
        "collection users: index name_1 is unique, and 1 value repeats, in 2 documents (one of them is a missing name): "
        "remove the repeats, or drop unique from the index"]


def test_a_count_that_cannot_be_had_is_said_and_the_step_stays():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total = 40
    users.repeating = OSError("operation exceeded time limit")
    plan = _planned(sink, _unique_name())
    assert plan["problems"] == []
    assert "create index users.name_1: could not count the repeats in 10 s" in plan["plan"]


def test_an_empty_collection_one_the_file_makes_and_an_index_that_is_not_unique_are_not_counted():
    sink = _sink()
    _sync(sink)
    users = _db(sink)["users"]
    users.total = 0
    assert "create index users.name_1" in _planned(sink, _unique_name())["plan"]
    plain = _data()
    plain["collections"]["users"]["indexes"]["name_1"] = {"keys": [{"field": "name", "order": 1}]}
    users.total = 40
    assert "create index users.name_1" in _planned(sink, plain)["plan"]
    assert users.aggregated == []
    fresh = _sink()
    assert "create index users.name_1" in _planned(fresh, _unique_name())["plan"]
    assert _db(fresh)["users"].aggregated == []


def test_a_rebuild_that_makes_an_index_unique_is_counted_and_one_that_stays_unique_is_not():
    sink = _sink()
    first = _data()
    first["collections"]["users"]["indexes"]["name_1"] = {"keys": [{"field": "name", "order": 1}]}
    _sync(sink, first)
    users = _db(sink)["users"]
    users.total = 40
    users.repeating = [{"_id": None, "values": 2, "documents": 5, "missing": 0}]
    changed = _unique_name()
    changed["collections"]["users"]["indexes"]["name_1"]["force"] = True
    assert _planned(sink, changed)["problems"] == [
        "collection users: index name_1 is unique, and 2 values repeat, in 5 documents: remove the repeats, or drop "
        "unique from the index"]
    users.repeating = []
    plan = _planned(sink, changed)
    assert "rebuild index users.name_1 (force): no value repeats" in plan["plan"]
    users.aggregated.clear()
    stays = _data()
    stays["collections"]["users"]["indexes"]["email_1"].update(sparse=True, force=True)
    _planned(sink, stays)
    assert users.aggregated == []


def test_the_pipeline_that_counts_repeats_makes_each_array_a_set_and_groups_once_by_the_keys():
    from app.pipeline.sinks.mongo_schema import _repeats_pipeline

    def as_set(field):
        return {"$cond": [{"$isArray": f"${field}"}, {"$setUnion": [f"${field}", []]}, f"${field}"]}

    plain = _repeats_pipeline(["a", "b.c"], sparse=False)
    assert plain[0] == {"$project": {"k0": as_set("a"), "k1": as_set("b.c")}}
    assert plain[1:3] == [{"$unwind": {"path": "$k0", "preserveNullAndEmptyArrays": True}},
                          {"$unwind": {"path": "$k1", "preserveNullAndEmptyArrays": True}}]
    assert plain[3] == {"$group": {"_id": {"k0": {"$ifNull": ["$k0", None]}, "k1": {"$ifNull": ["$k1", None]}},
                                   "n": {"$sum": 1}}}
    assert plain[4] == {"$match": {"n": {"$gt": 1}}}
    assert sum("$group" in stage for stage in plain) == 2
    sparse = _repeats_pipeline(["a", "b.c"], sparse=True)
    assert sparse[0] == {"$match": {"$or": [{"a": {"$exists": True}}, {"b.c": {"$exists": True}}]}}


# ── Size warnings ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_rebuild_a_unique_index_and_a_data_migration_on_a_large_collection_are_warned_about_and_still_run():
    sink = _sink()
    first = _data()
    _sync(sink, first)
    db = _db(sink)
    db["users"].total = 3_100_000
    changed = _data()
    changed["collections"]["users"]["indexes"]["email_1"].update(sparse=True, force=True)
    changed["collections"]["users"]["indexes"]["name_1"] = {"keys": [{"field": "name", "order": 1}], "unique": True}
    changed["migrations"]["0002_more"] = {"collection": "users", "filter": {}, "update": {"$set": {"x": 1}}}
    report = sink.plan(changed, "production", FILE)["reports"]
    assert ("rebuild index users.email_1 (force): the index is dropped first, so queries that used it scan the "
            "collection until the new one is built: users has about 3.1M documents here") in report
    assert ("create index users.name_1: it is unique, and fails part way if the documents there repeat a value: "
            "users has about 3.1M documents here") in report
    assert ("migration 0002_more: one updateMany over every document that matches, within 240 s: "
            "users has about 3.1M documents here") in report
    assert "rebuild index users.email_1 (force)" in _sync(sink, changed)["note"]       # said, and it ran


def test_a_small_collection_and_one_the_server_cannot_count_are_not_warned_about():
    sink = _sink()
    _sync(sink)
    changed = _data()
    changed["migrations"]["0002_more"] = {"collection": "users", "filter": {}, "update": {"$set": {"x": 1}}}
    _db(sink)["users"].total = 99_999
    assert sink.plan(changed, "production", FILE)["reports"] == []
    _db(sink)["users"].total = 10
    sink._settings = Settings.of("mongo", database="fallback",
                                 large_collection_documents=5)
    assert len(sink.plan(changed, "production", FILE)["reports"]) == 1
    _db(sink)["users"].estimated_document_count = lambda: (_ for _ in ()).throw(OSError("no"))
    assert sink.plan(changed, "production", FILE)["reports"] == []


def test_a_database_says_what_it_holds_one_entry_for_each_object():
    sink = _sink()
    _sync(sink)
    held = sink.contents("production")
    assert any(name.startswith("migration ") for name in held)
    assert "collection users" in held and "index users.email_1" in held
    assert "unique" in held["index users.email_1"] or "email" in held["index users.email_1"]
    assert not any("_vartrack_migrations" in name for name in held)


def test_two_environments_of_the_file_differ_by_what_one_has_not_run_yet():
    from app.pipeline import environment_compare as compare

    sink = _sink()
    _sync(sink, env="staging")
    found = compare.differences("staging", sink.contents("staging"), "production", sink.contents("production"))
    assert found and all(d["state"] == "only_a" for d in found)
    assert any(d["message"].startswith("index users.email_1 is in staging and not in production") for d in found)
