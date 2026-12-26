"""
tests/benchmark/test_git_poll_scale.py

What the Git poll costs as the rules and their environments grow (app/pipeline/git_poll.py, heads_to_ask): one read of
the ledger for the pass, so the time grows with the heads and not with the heads times the environments.

    VARTRACK_BENCHMARK=1 pytest tests/benchmark/test_git_poll_scale.py -q -s
"""
from __future__ import annotations

import statistics
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

for _m in ("pymongo", "git", "gitpython"):
    sys.modules.setdefault(_m, MagicMock())

from app.pipeline import git_poll, stage_sync, write_order  # noqa: E402
from app.ui import ledger  # noqa: E402
from tests.unit._fakes import FakeRedis  # noqa: E402

pytestmark = pytest.mark.benchmark

OLD = "a" * 40


def _rules(heads: int, repositories: int) -> list[dict]:
    return [{"platform": "gitea", "datasource": f"ds{i}", "tenant_id": "default",
             "repo_url": f"https://git.example/acme/configs{i % repositories}.git", "file_name": "app.yaml",
             "branch_map": {"main": "production"}} for i in range(heads)]


def _seconds(rules: list[dict]) -> float:
    fake = FakeRedis()
    with patch("app.ui.ledger._redis", return_value=fake), \
            patch("app.pipeline.git_credentials.credential_for", return_value=None):
        for rule in rules:
            ledger.record_target(tenant="default", platform="gitea", datasource=rule["datasource"], env="production",
                                 repo_url=rule["repo_url"], ref="main", revision=OLD, file_path="app.yaml",
                                 flat_data={"k": "v"}, secret_fields=[], commit_message="", author="", sync={})
            write_order.record_written(datasource=rule["datasource"],
                                       place=stage_sync.place_of(rule["datasource"], rule, "default", "production"),
                                       repo_url=rule["repo_url"], file_path="app.yaml", commit_sha=OLD,
                                       env="production")
        times = []
        for _ in range(3):
            start = time.perf_counter()
            assert len(git_poll.heads_to_ask(rules)) == len(rules)
            times.append(time.perf_counter() - start)
    return statistics.median(times)


def test_5000_heads_are_listed_in_under_300_ms_and_the_time_grows_with_the_heads():
    small, large = _seconds(_rules(500, 50)), _seconds(_rules(5000, 500))
    print(f"\nheads_to_ask: 500 heads {small * 1000:.0f} ms, 5000 heads {large * 1000:.0f} ms")
    assert large < 0.3
    assert large < small * 20          # 10 times the heads: about 10 to 15 times the time, not 100 (it was 750 times for 50)
