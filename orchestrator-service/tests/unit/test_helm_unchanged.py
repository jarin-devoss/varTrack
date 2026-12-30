"""A Helm release that already is what a sync would make it is not upgraded: no new revision for nothing.

A fake `helm` keeps releases in memory and answers `history`, `get values` and `upgrade` as Helm 3 does; FakeRedis
holds the record of how each release was last applied. Left alone only when the last revision is deployed, on the
configured chart, applied the same way, and holding Git's values; anything that cannot be told upgrades.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.pipeline.sinks.helm import HelmSink
from app.pipeline.sinks.settings import Settings
from app.pipeline.stage_sync import _decide_sync_mode
from app.utils.enums.sync_mode import SyncMode
from tests.unit._fakes import FakeRedis
from tests.unit.test_sink_commits import LABELS

SMART = SyncMode.GIT_SMART_REPAIR
UPSERT = SyncMode.GIT_UPSERT_ALL
WRITE = dict(datasource="helm", env="prod", repo="r", branch="main", commit_sha="abc", file_path="values.yaml",
             total_sources=1, labels=LABELS)
VALUES = {"replicaCount": "3", "image.tag": "1.4"}


class FakeHelm:
    """Releases in memory: {name: {"revision", "status", "chart", "values"}}."""

    def __init__(self) -> None:
        self.releases: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.fail: dict[str, str] = {}              # subcommand -> the stderr it fails with
        self.upgrade_status = "deployed"

    def run(self, cmd, **kwargs):
        args = list(cmd[1:])
        verb = "get values" if args[:2] == ["get", "values"] else args[0]
        self.calls.append(args)
        if verb in self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr=self.fail[verb])
        return getattr(self, verb.replace(" ", "_"))(args)

    def history(self, args):
        release = self.releases.get(args[1])
        if release is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: release: not found")
        row = {k: release[k] for k in ("revision", "status", "chart")}
        return SimpleNamespace(returncode=0, stdout=json.dumps([row]), stderr="")

    def get_values(self, args):
        release = self.releases.get(args[2])
        if release is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: release: not found")
        return SimpleNamespace(returncode=0, stdout=json.dumps(release["values"]), stderr="")

    def upgrade(self, args):
        name, chart = [a for a in args[1:] if a != "--install"][:2]
        sets = [args[i + 1] for i, a in enumerate(args) if a == "--set"]
        values: dict = dict(self.releases.get(name, {}).get("values", {})) if "--reuse-values" in args else {}
        for pair in sets:
            key, _, value = pair.partition("=")
            node = values
            *parents, leaf = key.split(".")
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = value
        version = args[args.index("--version") + 1] if "--version" in args else "0.1.0"
        previous = self.releases.get(name, {}).get("revision", 0)
        meta = Path(chart) / "Chart.yaml"
        if meta.is_file():                                      # a local chart: its own name and version
            fields = yaml.safe_load(meta.read_text())
            shown = f"{fields['name']}-{fields['version']}"
        else:
            shown = f"{chart.rsplit('/', 1)[-1]}-{version}"
        self.releases[name] = {"revision": previous + 1, "status": self.upgrade_status, "chart": shown,
                               "values": values}
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    def upgrades(self) -> int:
        return sum(1 for c in self.calls if c[0] == "upgrade")

    def reads(self, verb: str) -> int:
        return sum(1 for c in self.calls if " ".join(c[:2]).startswith(verb))


@pytest.fixture
def helm(monkeypatch):
    fake = FakeHelm()
    monkeypatch.setenv("HELM_BINARY", "helm")
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr("app.ui.ledger._redis", lambda: fake)
    return fake


def sink(rule=None, **settings) -> HelmSink:
    settings.setdefault("upgrade_strategy", "INSTALL_OR_UPGRADE")
    settings.setdefault("chart_name", "repo/checkout")
    settings.setdefault("release_name", "checkout")
    settings.setdefault("namespace", "shop")
    return HelmSink(settings=Settings.of("helm", **settings), rule_config=rule or {})


def sync(a_sink: HelmSink, values=None, mode=SMART) -> dict:
    return a_sink._write(flat_data=dict(values if values is not None else VALUES), sync_mode=mode, **WRITE)


def test_a_release_that_already_holds_the_values_is_left_at_its_revision(helm, redis):
    assert sync(sink())["written"] == 2                       # first sync: not installed
    out = sync(sink())
    assert out == {"written": 0, "unchanged": 2, "note": "release checkout left at revision 1"}
    assert helm.upgrades() == 1


def test_a_changed_value_is_applied(helm, redis):
    sync(sink())
    out = sync(sink(), {**VALUES, "replicaCount": "5"})
    assert out["written"] == 2 and helm.upgrades() == 2


def test_a_key_removed_from_git_is_applied(helm, redis):
    sync(sink())
    assert sync(sink(), {"replicaCount": "3"})["written"] == 1 and helm.upgrades() == 2


def test_another_chart_version_is_applied(helm, redis):
    sync(sink(chart_version="1.0.0"))
    sync(sink(chart_version="1.0.1"))
    assert helm.upgrades() == 2
    sync(sink(chart_version="1.0.1"))
    assert helm.upgrades() == 2


def test_a_release_on_another_chart_than_the_pinned_one_is_applied(helm, redis):
    sync(sink(chart_version="1.0.0"))
    helm.releases["checkout"]["chart"] = "checkout-1.1.0"     # upgraded by hand with the same values
    sync(sink(chart_version="1.0.0"))
    assert helm.upgrades() == 2


def test_a_version_range_is_not_compared_with_the_release_s_chart(helm, redis):
    sync(sink(chart_version="^1.0.0"))
    sync(sink(chart_version="^1.0.0"))
    assert helm.upgrades() == 1


@pytest.mark.parametrize("setting", [{"wait": True}, {"atomic": True}, {"extra_flags": ["--skip-crds"]},
                                     {"chart_repo": "https://charts.example.com"}, {"max_history": 3}])
def test_another_way_of_applying_is_applied(helm, redis, setting):
    sync(sink())
    sync(sink(**setting))
    assert helm.upgrades() == 2


def test_another_way_of_passing_values_is_applied(helm, redis):
    sync(sink())
    sync(sink(rule={"helm_values_mode": "file"}), mode=SMART)
    assert helm.upgrades() == 2


def test_an_edited_local_chart_is_applied(helm, redis, tmp_path):
    chart = tmp_path / "checkout"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: checkout\nversion: 0.1.0\n")
    template = chart / "templates" / "deployment.yaml"
    template.write_text("kind: Deployment\n")
    sync(sink(chart_name=str(chart)))
    sync(sink(chart_name=str(chart)))
    assert helm.upgrades() == 1
    template.write_text("kind: Deployment\nmetadata: {}\n")
    sync(sink(chart_name=str(chart)))
    assert helm.upgrades() == 2


def test_a_release_off_the_local_chart_s_version_is_applied(helm, redis, tmp_path):
    chart = tmp_path / "checkout"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: checkout\nversion: 0.1.0\n")
    sync(sink(chart_name=str(chart)))
    helm.releases["checkout"]["chart"] = "checkout-0.2.0"
    sync(sink(chart_name=str(chart)))
    assert helm.upgrades() == 2


@pytest.mark.parametrize("status", ["failed", "pending-upgrade", "superseded"])
def test_a_release_whose_last_revision_is_not_deployed_is_applied(helm, redis, status):
    sync(sink())
    helm.releases["checkout"]["status"] = status
    sync(sink())
    assert helm.upgrades() == 2


def test_without_a_record_the_release_is_applied_once(helm, redis):
    helm.releases["checkout"] = {"revision": 4, "status": "deployed", "chart": "checkout-0.1.0",
                                 "values": {"replicaCount": "3", "image": {"tag": "1.4"}}}
    sync(sink())
    sync(sink())
    assert helm.upgrades() == 1


def test_a_failed_upgrade_is_not_recorded(helm, redis):
    helm.fail["upgrade"] = "boom"
    with pytest.raises(RuntimeError, match="boom"):
        sync(sink())
    assert redis.values == {}


def test_redis_that_does_not_answer_means_an_upgrade(helm, redis):
    sync(sink())
    redis.fail = True
    assert sync(sink())["written"] == 2 and helm.upgrades() == 2


@pytest.mark.parametrize("verb", ["history", "get values"])
def test_a_release_that_cannot_be_read_is_applied_and_says_so(helm, redis, verb):
    sync(sink())
    helm.fail[verb] = "forbidden"
    out = sync(sink())
    assert out["written"] == 2 and helm.upgrades() == 2
    assert out["sync_mode"] == "GIT_UPSERT_ALL"
    # What helm printed stays in the log; the note says what failed, and the id that finds it.
    assert re.fullmatch(r"could not read the release: read release \S+ failed \(error [0-9a-f]{8}\); upgraded", out["note"])
    assert "forbidden" not in out["note"]


def test_upsert_all_upgrades_every_time(helm, redis):
    sync(sink(), mode=UPSERT)
    sync(sink(), mode=UPSERT)
    assert helm.upgrades() == 2 and helm.reads("history") == 0


def test_reuse_values_compares_only_our_keys(helm, redis):
    sync(sink(upgrade_strategy="VALUES_ONLY"))
    helm.releases["checkout"]["values"]["someone"] = "else"
    assert sync(sink(upgrade_strategy="VALUES_ONLY"))["written"] == 0
    assert helm.upgrades() == 1


def test_the_change_log_s_read_is_the_write_s_read(helm, redis):
    sync(sink())
    a_sink = sink()
    a_sink.read_values(["replicaCount"], "helm", "prod")
    sync(a_sink)
    assert helm.reads("get values") == 1
    sync(a_sink)                                              # the read is used once
    assert helm.reads("get values") == 2


def test_a_release_compares_first_whatever_the_number_of_keys():
    release = Settings.of("helm", upgrade_strategy="INSTALL_OR_UPGRADE")
    values_file = Settings.of("helm")
    assert HelmSink.compares_first(release, {}) and not HelmSink.compares_first(values_file, {})
    for size in (1, 500, 501):
        assert _decide_sync_mode(size, SyncMode.AUTO, True) == SMART
        assert _decide_sync_mode(size, SyncMode.UNSPECIFIED, True) == SMART
        assert _decide_sync_mode(size, UPSERT, True) == UPSERT
    assert _decide_sync_mode(10, SyncMode.AUTO, False) == UPSERT
