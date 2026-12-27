"""
tests/conftest.py

Session-level stub setup for heavy dependencies that are not installed
in the test environment or require live infrastructure.

Executed before any test module is imported, so stubs are present for
every file in the test session.

Dependencies stubbed:
  pymongo       — MongoDB client (no Mongo server in unit tests)
  git / gitpython— GitPython (no repos in unit tests)

Dependencies NOT stubbed (real packages used):
  celery         — installed as a real package; stubs would break submodule
                   imports (celery.schedules, celery.app, etc.)
  fastapi / httpx— installed and required for router tests
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

# The generated proto stubs (buf generate), as PYTHONPATH has them in the image.
_GENERATED = Path(__file__).resolve().parents[1] / "app" / "generated" / "proto" / "python"
if _GENERATED.is_dir() and str(_GENERATED) not in sys.path:
    sys.path.insert(0, str(_GENERATED))

# ── Register stubs before any app module is imported ─────────────────────────

_STUBS = {
    # MongoDB client
    "pymongo": MagicMock(),
    "pymongo.errors": MagicMock(),
    "pymongo.operations": MagicMock(),
    # GitPython (no repos in unit tests)
    "git": MagicMock(),
    "gitpython": MagicMock(),
    # Sink heavy-dependency stubs (libraries not installed in test env)
    "redis": MagicMock(),
    "boto3": MagicMock(),
    "botocore": MagicMock(),
    "kubernetes": MagicMock(),
    "kazoo": MagicMock(),
    "kazoo.client": MagicMock(),
    "kazoo.exceptions": MagicMock(),
    "hvac": MagicMock(),
    "hvac.exceptions": MagicMock(),
    "paramiko": MagicMock(),
}

for _name, _mock in _STUBS.items():
    sys.modules.setdefault(_name, _mock)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _nothing_held_between_tests():
    """What the API holds of the ledger (app/ui/snapshot.py) and of the rule views belongs to one test."""
    from app.ui import access, snapshot, views
    for held in (snapshot.forget, views.forget_views, access.forget_answers):
        held()
    yield
    for held in (snapshot.forget, views.forget_views, access.forget_answers):
        held()


@pytest.fixture(autouse=True)
def _redis_client_is_the_stub(request, monkeypatch):
    """redis is a MagicMock here (above), so the guarded client class cannot be built from it: a test that reaches
    app.utils.redis_client.connect gets a MagicMock, as it did when the code called redis.from_url. Only the tests of
    the client itself (test_redis_client.py) build the real class."""
    if request.node.fspath.basename == "test_redis_client.py":
        return
    from app.utils import redis_client
    monkeypatch.setattr(redis_client, "guarded_class", lambda: MagicMock())
