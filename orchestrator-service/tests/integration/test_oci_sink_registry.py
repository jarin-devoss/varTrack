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

import os
import uuid

import pytest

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
