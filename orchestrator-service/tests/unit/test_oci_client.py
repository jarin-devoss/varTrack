"""
tests/unit/test_oci_client.py
─────────────────────────────
The registry client (app/utils/oci) against a registry in a thread (tests/unit/oci_fake.py): its sign-in, what it does
and does not send, what it checks, what it tries again, and that no secret reaches a log.
"""
from __future__ import annotations

import json
import logging

import pytest
import requests

from app.utils.oci import OciClient, OciError, OciNotFound, OciUnreachable, artifact
from tests.unit.oci_fake import FakeRegistry, sha

NAME = "acme/config"


def client(reg: FakeRegistry, **kw) -> OciClient:
    kw.setdefault("insecure", True)
    kw.setdefault("timeout", 5)
    kw.setdefault("sleep", lambda _s: None)
    return OciClient(reg.address, NAME, **kw)


def push(c: OciClient, files: dict[str, bytes], tag: str = "production", **annotations: str) -> artifact.Built:
    built = artifact.build(files, annotations)
    c.push_blob(artifact.EMPTY_CONFIG)
    c.push_blob(built.layer)
    c.put_manifest(tag, built.manifest)
    return built


# ── what it reads and writes ─────────────────────────────────────────────────────────────────────────────


def test_what_is_pushed_is_pulled_byte_for_byte():
    with FakeRegistry() as reg:
        c = client(reg)
        files = {"config/values.yaml": b"# kept\nport: 8080\n", "config/other.json": b'{"a": 1}'}
        built = push(c, files)

        assert c.head_manifest("production") == built.digest
        manifest, raw, digest = c.get_manifest("production")
        assert digest == built.digest and raw == built.manifest
        layer_digest, _ = artifact.layer_of(manifest)
        assert artifact.read_layer(c.get_blob(layer_digest)) == files


def test_a_tag_that_does_not_exist_is_none_and_a_manifest_that_does_not_exist_says_so():
    with FakeRegistry() as reg:
        c = client(reg)
        assert c.head_manifest("nothing") is None
        with pytest.raises(OciNotFound):
            c.get_manifest("nothing")


def test_a_blob_the_registry_has_is_not_uploaded_again():
    with FakeRegistry() as reg:
        c = client(reg)
        c.push_blob(b"layer")
        c.push_blob(b"layer")
        assert len(reg.calls("POST", "uploads")) == 1


def test_a_location_that_is_relative_and_already_has_a_query_is_followed():
    with FakeRegistry() as reg:
        c = client(reg)
        digest = c.push_blob(b"layer")        # the fake answers with /v2/<name>/blobs/uploads/<id>?_state=x
        assert reg.blobs[digest] == b"layer"


def test_a_digest_that_is_not_the_bytes_is_refused():
    with FakeRegistry() as reg:
        c = client(reg)
        digest = c.push_blob(b"layer")
        reg.blobs[digest] = b"someone else's bytes"
        with pytest.raises(OciError, match="other bytes"):
            c.get_blob(digest)


def test_a_manifest_that_is_not_the_bytes_of_its_digest_is_refused():
    with FakeRegistry() as reg:
        c = client(reg)
        built = push(c, {"a.yaml": b"a: 1\n"})
        reg.manifests[f"{NAME}@{built.digest}"] = built.manifest + b" "      # edited behind the registry's back
        with pytest.raises(OciError, match="came back with digest"):
            c.get_manifest(built.digest)


def test_an_image_index_is_refused_because_varTrack_wrote_none():
    with FakeRegistry() as reg:
        index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                            "manifests": []}).encode()
        reg.move_tag(NAME, "multi", index)
        with pytest.raises(ValueError, match="image index"):
            client(reg).get_manifest("multi")


def test_a_redirect_to_storage_is_followed_without_the_authorization_header():
    with FakeRegistry(("basic", "vt", "secret"), redirect_blobs=True) as reg:
        c = client(reg, username="vt", password="secret")
        digest = c.push_blob(b"layer")
        assert c.get_blob(digest) == b"layer"
        assert reg.storage_auth == [None]


# ── signing in ───────────────────────────────────────────────────────────────────────────────────────────


def test_a_bearer_token_is_fetched_once_and_reused():
    with FakeRegistry(("bearer", "vt", "secret")) as reg:
        c = client(reg, username="vt", password="secret")
        push(c, {"a.yaml": b"a: 1\n"})
        c.head_manifest("production")
        assert reg.token_calls == 1


def test_an_expired_token_is_fetched_again():
    now = [1000.0]
    with FakeRegistry(("bearer", "vt", "secret"), token_life=5) as reg:
        c = client(reg, username="vt", password="secret", clock=lambda: now[0])
        c.head_manifest("x")
        now[0] += 100
        reg.tokens.clear()                  # the registry forgot it, as it would
        c.head_manifest("x")
        assert reg.token_calls == 2


def test_basic_auth_is_used_when_the_registry_asks_for_it():
    with FakeRegistry(("basic", "vt", "secret")) as reg:
        c = client(reg, username="vt", password="secret")
        assert c.head_manifest("x") is None


def test_a_wrong_password_fails_at_once_with_the_registrys_reason_and_is_not_retried():
    sleeps: list[float] = []
    with FakeRegistry(("bearer", "vt", "secret")) as reg:
        c = client(reg, username="vt", password="wrong", sleep=sleeps.append)
        with pytest.raises(OciError, match="refused the credentials") as caught:
            c.head_manifest("x")
        assert caught.value.status == 401 and "wrong user or password" in str(caught.value)
        assert sleeps == [] and reg.token_calls == 1


def test_no_credentials_for_a_registry_that_wants_them_is_a_401_that_says_so():
    with FakeRegistry(("basic", "vt", "secret")) as reg:
        with pytest.raises(OciError, match="refused") as caught:
            client(reg).head_manifest("x")
        assert caught.value.status == 401


# ── trying again ─────────────────────────────────────────────────────────────────────────────────────────


def test_429_is_tried_again_after_one_second_then_three():
    sleeps: list[float] = []
    with FakeRegistry() as reg:
        reg.script[("HEAD", "/v2/acme/config/manifests/")] = [429, 503]
        c = client(reg, sleep=sleeps.append)
        assert c.head_manifest("x") is None
        assert sleeps == [1.0, 3.0]


def test_403_is_not_tried_again():
    sleeps: list[float] = []
    with FakeRegistry() as reg:
        reg.script[("PUT", "/v2/acme/config/manifests/")] = [403]
        c = client(reg, sleep=sleeps.append)
        c.push_blob(artifact.EMPTY_CONFIG)
        built = artifact.build({"a": b"a"}, {})
        c.push_blob(built.layer)
        with pytest.raises(OciError) as caught:
            c.put_manifest("production", built.manifest)
        assert caught.value.status == 403 and sleeps == []


def test_a_registry_that_stays_down_ends_as_a_failure_the_poll_tries_again():
    from app.pipeline import push_attempts
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with FakeRegistry() as reg:
        reg.script[("HEAD", "/v2/")] = [503] * 50
        c = client(reg, timeout=10, sleep=sleep, clock=lambda: now[0])
        with pytest.raises(OciError) as caught:
            c.head_manifest("x")
        assert caught.value.status == 503 and push_attempts.is_passing(caught.value)
        assert now[0] <= 10


def test_a_registry_that_does_not_answer_is_unreachable_and_passing():
    from app.pipeline import push_attempts
    reg = FakeRegistry()
    address = reg.address
    reg.close()
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    c = OciClient(address, NAME, insecure=True, timeout=10, sleep=sleep, clock=lambda: now[0])
    with pytest.raises(OciUnreachable) as caught:
        c.head_manifest("x")
    assert push_attempts.is_passing(caught.value)


# ── what is never said ───────────────────────────────────────────────────────────────────────────────────


def test_no_secret_reaches_a_log_or_an_error(caplog):
    with caplog.at_level(logging.DEBUG):
        with FakeRegistry(("bearer", "vt", "s3cr3t-password")) as reg:
            c = client(reg, username="vt", password="s3cr3t-password")
            push(c, {"a.yaml": b"a: 1\n"})
            token = next(iter(reg.tokens))
            with pytest.raises(OciError) as caught:
                OciClient(reg.address, NAME, username="vt", password="wrong", insecure=True,
                          sleep=lambda _s: None).head_manifest("x")
    assert "s3cr3t-password" not in caplog.text and token not in caplog.text
    assert "wrong" not in str(caught.value).replace("wrong user or password", "")


def test_a_registry_with_a_user_name_in_it_is_refused():
    for bad in ("vt:secret@ghcr.io", "https://ghcr.io", "ghcr.io/acme"):
        with pytest.raises(ValueError, match="host or host:port"):
            OciClient(bad, NAME)


def test_tls_is_checked_unless_insecure_says_otherwise():
    sent: list[dict] = []

    class Session:
        def request(self, method, url, **kw):
            sent.append({"url": url, **kw})
            raise OciUnreachable("stop")

        def get(self, url, **kw):
            raise requests.ConnectionError("no tls here")

    strict = OciClient("registry.example", NAME, session=Session(), timeout=0.01, sleep=lambda _s: None)
    with pytest.raises(OciError):
        strict.head_manifest("x")
    assert sent[0]["url"].startswith("https://registry.example/") and sent[0]["verify"] is True

    sent.clear()
    loose = OciClient("registry.example", NAME, session=Session(), insecure=True, timeout=0.01, sleep=lambda _s: None)
    with pytest.raises(OciError):
        loose.head_manifest("x")
    assert sent[0]["url"].startswith("http://registry.example/") and sent[0]["verify"] is False


# ── the artifact ─────────────────────────────────────────────────────────────────────────────────────────


def test_the_same_files_give_the_same_digest_whatever_order_they_come_in():
    one = artifact.build({"b.yaml": b"b: 1\n", "a/x.yaml": b"x: 1\n"}, {"k": "v"})
    two = artifact.build({"a/x.yaml": b"x: 1\n", "b.yaml": b"b: 1\n"}, {"k": "v"})
    assert one.digest == two.digest and one.layer == two.layer


def test_a_changed_file_or_a_changed_annotation_is_a_new_digest():
    base = artifact.build({"a.yaml": b"a: 1\n"}, {"k": "v"})
    assert artifact.build({"a.yaml": b"a: 2\n"}, {"k": "v"}).digest != base.digest
    assert artifact.build({"a.yaml": b"a: 1\n"}, {"k": "w"}).digest != base.digest


def test_a_layer_has_no_time_owner_or_file_name_in_it():
    import gzip
    import io
    import tarfile
    built = artifact.build({"a.yaml": b"a: 1\n"}, {})
    assert built.layer[4:8] == b"\x00\x00\x00\x00"                       # gzip's own time
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(built.layer))) as tar:
        (member,) = tar.getmembers()
    assert (member.mtime, member.uid, member.gid, member.uname, member.gname, member.mode) == (0, 0, 0, "", "", 0o644)


def test_a_layer_that_leaves_the_artifact_or_holds_a_link_is_refused():
    import io
    import tarfile
    for name, kind in (("../outside.yaml", tarfile.REGTYPE), ("/abs.yaml", tarfile.REGTYPE), ("link", tarfile.SYMTYPE)):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as tar:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = "elsewhere" if kind == tarfile.SYMTYPE else ""
            tar.addfile(info, io.BytesIO(b""))
        with pytest.raises(ValueError):
            artifact.read_layer(raw.getvalue())


def test_a_manifest_is_the_one_the_registry_gets_and_its_digest_is_of_those_bytes():
    built = artifact.build({"a.yaml": b"a: 1\n"}, {"org.opencontainers.image.revision": "main@sha1:abc"})
    manifest = json.loads(built.manifest)
    assert manifest["artifactType"] == artifact.ARTIFACT_TYPE
    assert manifest["config"]["mediaType"] == artifact.EMPTY_TYPE and manifest["config"]["size"] == 2
    assert manifest["layers"][0]["mediaType"] == "application/vnd.oci.image.layer.v1.tar+gzip"
    assert built.digest == sha(built.manifest)
