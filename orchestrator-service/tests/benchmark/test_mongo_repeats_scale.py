"""
tests/benchmark/test_mongo_repeats_scale.py

What counting the repeats of a unique index costs on a large collection (app/pipeline/sinks/mongo_schema.py,
_repeats_pipeline): one group, so a million documents are counted in seconds. Needs a MongoDB server:

    VARTRACK_BENCHMARK=1 VARTRACK_TEST_MONGO_STANDALONE=mongodb://localhost:27118 \
        pytest tests/benchmark/test_mongo_repeats_scale.py -q -s
"""
from __future__ import annotations

import os
import sys
import time

import pytest

# tests/conftest.py puts a stand-in for pymongo in sys.modules; the benchmark needs the real client, so it takes it and
# puts the stand-in back.
_STUBBED = ("pymongo", "pymongo.errors", "pymongo.operations")
_stand_ins = {name: sys.modules.pop(name) for name in _STUBBED if name in sys.modules}
try:
    import pymongo as real_pymongo
except ImportError:                                           # pragma: no cover
    real_pymongo = None
finally:
    sys.modules.update(_stand_ins)

from app.pipeline.sinks.mongo_schema import _COUNT_MILLISECONDS, _repeats_pipeline

pytestmark = pytest.mark.benchmark

URL = os.environ.get("VARTRACK_TEST_MONGO_STANDALONE", "")
DOCUMENTS = 1_000_000
BATCH = 20_000


@pytest.fixture(scope="module")
def collection():
    if not URL:
        pytest.skip("VARTRACK_TEST_MONGO_STANDALONE names no server")
    if real_pymongo is None:
        pytest.skip("pymongo is not installed")
    client = real_pymongo.MongoClient(URL, serverSelectionTimeoutMS=5000)
    db = client["vartrack_benchmark"]
    db.drop_collection("users")
    users = db["users"]
    for start in range(0, DOCUMENTS, BATCH):
        users.insert_many([{"email": f"user{twin}@example.com", "org": twin % 50, "tags": [f"t{j % 7}", f"t{j % 11}", f"t{j % 7}"]}
                           for j in range(start, min(DOCUMENTS, start + BATCH))
                           for twin in [j if j % 100 else j - 1]], ordered=False)
    yield users
    client.drop_database("vartrack_benchmark")
    client.close()


def _count(users, fields: list[str]) -> tuple[float, list[dict]]:
    started = time.monotonic()
    found = list(users.aggregate(_repeats_pipeline(fields, False), maxTimeMS=_COUNT_MILLISECONDS, allowDiskUse=True))
    return time.monotonic() - started, found


def test_a_million_documents_are_counted_in_seconds(collection):
    for label, fields in (("one field", ["email"]), ("two fields", ["email", "org"]), ("an array field", ["tags"])):
        seconds, found = _count(collection, fields)
        print(f"repeats over {DOCUMENTS:,} documents, {label}: {seconds * 1000:.0f} ms")
        assert seconds < 10, f"{label}: {seconds:.1f} s"
        assert found and found[0]["values"] > 0


def test_the_count_is_exact_on_a_million_documents(collection):
    _seconds, found = _count(collection, ["email"])
    # every hundredth document takes the e-mail of the one before it: 9,999 pairs in a million
    assert found[0]["values"] == DOCUMENTS // 100 - 1
    assert found[0]["documents"] == 2 * (DOCUMENTS // 100 - 1)
