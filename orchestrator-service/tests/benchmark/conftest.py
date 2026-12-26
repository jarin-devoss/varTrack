"""
tests/benchmark/conftest.py

The benchmarks say how a part scales. They take time and depend on the machine, so they run only when asked for:

    VARTRACK_BENCHMARK=1 pytest tests/benchmark -q
"""
from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("VARTRACK_BENCHMARK") == "1":
        return
    skip = pytest.mark.skip(reason="a benchmark: set VARTRACK_BENCHMARK=1 to run it")
    for item in items:
        if "benchmark" in item.keywords:
            item.add_marker(skip)
