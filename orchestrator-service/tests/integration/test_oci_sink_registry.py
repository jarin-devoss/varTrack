"""
tests/integration/test_oci_sink_registry.py

The registry client and the oci sink against a real registry (registry:2): what a unit test's fake registry only models.

Skipped unless VARTRACK_TEST_REGISTRY names a registry to use, and VARTRACK_TEST_REGISTRY_AUTH one that asks for a
user and password (the password is "vt-pass" and the user "vt"). A throwaway pair; repositories named vt-test-* are
written to:

    docker run --rm -d -p 25000:5000 registry:2
    docker run --rm httpd:2 htpasswd -Bbn vt vt-pass > htpasswd
    docker run --rm -d -p 25001:5000 -v ./htpasswd:/auth/htpasswd:ro -e REGISTRY_AUTH=htpasswd \\
        -e REGISTRY_AUTH_HTPASSWD_REALM=vt -e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd registry:2
    VARTRACK_TEST_REGISTRY=127.0.0.1:25000 VARTRACK_TEST_REGISTRY_AUTH=127.0.0.1:25001 \\
        python -m pytest tests/integration/test_oci_sink_registry.py
"""
from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace

import pytest

from app.parsers import loader
from app.pipeline import transformer
from app.pipeline.sinks.oci import OciSink
from app.pipeline.sinks.settings import Settings
from app.ui import ledger
from app.utils.enums.sync_mode import SyncMode
from app.utils.oci import OciClient, OciError, artifact

OPEN = os.environ.get("VARTRACK_TEST_REGISTRY", "")
AUTH = os.environ.get("VARTRACK_TEST_REGISTRY_AUTH", "")
USER, PASSWORD = "vt", "vt-pass"

pytestmark = pytest.mark.skipif(not (OPEN or AUTH), reason="set VARTRACK_TEST_REGISTRY to a registry:2 to run")

REGISTRIES = [pytest.param((OPEN, "", ""), id="no-auth", marks=pytest.mark.skipif(not OPEN, reason="no open registry")),
              pytest.param((AUTH, USER, PASSWORD), id="htpasswd",
                           marks=pytest.mark.skipif(not AUTH, reason="no registry with auth"))]


def repository() -> str:
    return f"vt-test-{uuid.uuid4().hex[:10]}/config"


@pytest.fixture(params=REGISTRIES)
def registry(request):
    return request.param


def client(registry, name: str | None = None, **kw) -> OciClient:
    address, user, password = registry
    return OciClient(address, name or repository(), username=user, password=password, insecure=True, timeout=30, **kw)


def push(c: OciClient, files: dict[str, bytes], tag: str, **annotations: str) -> artifact.Built:
    built = artifact.build(files, annotations)
    c.push_blob(artifact.EMPTY_CONFIG)
    c.push_blob(built.layer)
    c.put_manifest(tag, built.manifest)
    return built


def test_a_push_is_pulled_byte_for_byte(registry):
    c = client(registry)
    files = {"config/values.yaml": b"# a comment\nport: 8080\nname: \"quoted\"\n", "config/b.json": b'{"a": [1, 2]}'}
    built = push(c, files, "production", **{"org.opencontainers.image.revision": "main@sha1:abc123"})

    assert c.head_manifest("production") == built.digest
    manifest, _, _ = c.get_manifest("production")
    assert manifest["annotations"]["org.opencontainers.image.revision"] == "main@sha1:abc123"
    assert artifact.read_layer(c.get_blob(artifact.layer_of(manifest)[0])) == files


def test_the_same_files_twice_are_the_same_digest_and_a_second_push_uploads_nothing(registry):
    c = client(registry)
    first = push(c, {"a.yaml": b"a: 1\n"}, "production")
    again = artifact.build({"a.yaml": b"a: 1\n"}, {})
    assert again.digest == first.digest
    assert c.blob_exists(again.layer_digest) and c.blob_exists(artifact.digest_of(artifact.EMPTY_CONFIG))


def test_a_second_tag_is_the_same_digest_and_the_first_still_pulls_the_old_content(registry):
    c = client(registry)
    old = push(c, {"a.yaml": b"a: 1\n"}, "production")
    c.put_manifest("production-" + old.digest[7:19], old.manifest)
    new = push(c, {"a.yaml": b"a: 2\n"}, "production")

    assert c.head_manifest("production") == new.digest
    assert c.head_manifest("production-" + old.digest[7:19]) == old.digest
    manifest, _, _ = c.get_manifest("production-" + old.digest[7:19])
    assert artifact.read_layer(c.get_blob(artifact.layer_of(manifest)[0])) == {"a.yaml": b"a: 1\n"}


def test_a_tag_that_is_not_there_is_none(registry):
    assert client(registry).head_manifest("production") is None


def test_a_wrong_password_is_refused_with_the_registrys_reason():
    if not AUTH:
        pytest.skip("no registry with auth")
    c = OciClient(AUTH, repository(), username=USER, password="not-the-password", insecure=True, timeout=10)
    with pytest.raises(OciError) as caught:
        c.head_manifest("production")
    assert caught.value.status == 401
    assert "not-the-password" not in str(caught.value)


# ── the sink ─────────────────────────────────────────────────────────────────────────────────────────────

SHA = "c0ffee" * 6 + "abcd"


class Redis(dict):
    def lock(self, *_a, **_k):
        return SimpleNamespace(acquire=lambda: True, release=lambda: None)

    def set(self, key, value, **_k):
        self[key] = value


@pytest.fixture
def ledger_store(monkeypatch):
    store = Redis()
    monkeypatch.setattr(ledger, "_redis", lambda: store)
    return store


def _rule(**options):
    return {"platform": "github", "datasource": "oci-config", "repositories": ["acme/checkout"],
            "file_name": "values.yaml", "branch_map": {"main": "production", "develop": "staging"}, **options}


def _sink(registry, name: str, rule=None, **fields) -> OciSink:
    address, user, password = registry
    extra = {"username": user, "password": password} if user else {}
    settings = Settings.of("oci", "oci-config", repository=f"{address}/{name}", insecure=True, **extra, **fields)
    return OciSink(settings=settings, rule_config=rule or _rule(), tenant_id="default")


def _write(sink, text="replicas: 3\n", file_path="values.yaml", env="production", sha=SHA):
    parsed = loader.load(text, file_path)
    flat = transformer._flatten(parsed)
    sink.write(flat_data=flat, data=transformer.file_shape(parsed, flat, {}), source_text=text,
               sync_mode=SyncMode.GIT_UPSERT_ALL, datasource="oci-config", env=env, repo="acme/checkout", branch="main",
               commit_sha=sha, file_path=file_path)


def _pulled(registry, name: str, tag: str) -> dict[str, bytes]:
    c = client(registry, name)
    manifest, _, _ = c.get_manifest(tag)
    return artifact.read_layer(c.get_blob(artifact.layer_of(manifest)[0]))


def test_the_sink_pushes_and_what_is_pulled_is_what_git_has_byte_for_byte(registry, ledger_store):
    name = repository()
    text = "# kept\nreplicas: 3\nimage:\n  tag: \"v1\"\n"
    sink = _sink(registry, name)
    _write(sink, text)
    digest = sink.commit("production")

    c = client(registry, name)
    assert c.head_manifest("production") == digest == c.head_manifest("production-" + SHA[:12])
    assert _pulled(registry, name, "production") == {"values.yaml": text.encode()}


def test_the_same_commit_twice_pushes_nothing_the_second_time(registry, ledger_store):
    name = repository()
    first = _sink(registry, name)
    _write(first)
    digest = first.commit("production")
    again = _sink(registry, name)
    _write(again)
    assert again.commit("production") is None
    assert client(registry, name).head_manifest("production") == digest


def test_a_changed_file_moves_the_tag_and_the_first_immutable_tag_still_pulls_the_old_content(registry, ledger_store):
    name = repository()
    one = _sink(registry, name)
    _write(one, "replicas: 3\n", sha="1" * 40)
    one.commit("production")
    two = _sink(registry, name)
    _write(two, "replicas: 5\n", sha="2" * 40)
    two.commit("production")
    assert _pulled(registry, name, "production") == {"values.yaml": b"replicas: 5\n"}
    assert _pulled(registry, name, "production-" + "1" * 12) == {"values.yaml": b"replicas: 3\n"}


def test_a_prune_leaves_the_file_out_of_the_next_artifact(registry, ledger_store):
    name = repository()
    one = _sink(registry, name)
    _write(one, "a: 1\n", file_path="a.yaml")
    _write(one, "b: 1\n", file_path="b.yaml")
    one.commit("production")
    two = _sink(registry, name)
    assert two.delete_file_data("oci-config", "production", "b.yaml") == 1
    _write(two, "a: 2\n", file_path="a.yaml")
    two.commit("production")
    assert _pulled(registry, name, "production") == {"a.yaml": b"a: 2\n"}


def test_drift_is_seen_and_the_tag_is_put_back_on_the_artifact_varTrack_pushed(registry, ledger_store):
    name = repository()
    one = _sink(registry, name)
    _write(one, "replicas: 3\n", sha="1" * 40)
    pushed = one.commit("production")

    c = client(registry, name)
    hand = artifact.build({"values.yaml": b"replicas: 99\n"}, {})
    c.push_blob(artifact.EMPTY_CONFIG)
    c.push_blob(hand.layer)
    c.put_manifest("production", hand.manifest)

    seen = _sink(registry, name)
    assert seen.read_values(["replicas"], "oci-config", "production") == {"replicas": "99"}
    assert seen.drift_note("production") == (
        f"the tag production was moved outside varTrack (now {hand.digest}, varTrack pushed {pushed})")

    heal = _sink(registry, name)
    _write(heal, "replicas: 3\n", sha="2" * 40)                 # the heal is a sync of Git's file again
    assert heal.commit("production") == pushed
    assert c.head_manifest("production") == pushed
    assert json.loads(c.get_manifest(pushed)[1])["annotations"]["org.opencontainers.image.revision"].endswith("1" * 40)


def test_a_wrong_password_fails_the_commit_with_nothing_pushed(ledger_store):
    if not AUTH:
        pytest.skip("no registry with auth")
    name = repository()
    sink = _sink((AUTH, USER, "not-the-password"), name)
    _write(sink)
    with pytest.raises(OciError) as caught:
        sink.commit("production")
    assert caught.value.status == 401
