"""The oci sink, against a registry in a thread (tests/unit/oci_fake.py): one artifact per environment, the same files the
same digest, nothing pushed when nothing changed, the immutable tag before the moving one, the others' files kept, what
refuses a secret or a rule, and what it reads back."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.parsers import loader
from app.pipeline import oci_rules, transformer
from app.pipeline.destinations import destination_of
from app.pipeline.sinks.oci import OciSink
from app.pipeline.sinks.settings import Settings
from app.ui import ledger
from app.utils.enums.sync_mode import SyncMode
from app.utils.oci import artifact
from tests.unit.oci_fake import FakeRegistry

SHA = "a1b2c3d4e5f6" + "0" * 28
NAME = "acme/checkout-config"


class Redis(dict):
    def lock(self, *_a, **_k):
        return SimpleNamespace(acquire=lambda: True, release=lambda: None)

    def set(self, key, value, **_k):
        self[key] = value


@pytest.fixture
def registry(monkeypatch):
    store = Redis()
    monkeypatch.setattr(ledger, "_redis", lambda: store)
    with FakeRegistry() as reg:
        reg.store = store
        yield reg


def _settings(reg, **fields):
    return Settings.of("oci", "oci-config", repository=f"{reg.address}/{NAME}", insecure=True, **fields)


def _rule(**options):
    return {"platform": "github", "datasource": "oci-config", "repositories": ["acme/checkout"],
            "file_name": "values.yaml", "branch_map": {"main": "production", "develop": "staging"}, **options}


def _sink(reg, rule=None, **fields):
    return OciSink(settings=_settings(reg, **fields), rule_config=rule or _rule(), tenant_id="default")


def _write(sink, text="replicas: 3\n", file_path="values.yaml", env="production", sha=SHA, secret_fields=()):
    parsed = loader.load(text, file_path)
    flat = transformer._flatten(parsed)
    return flat, sink.write(flat_data=flat, data=transformer.file_shape(parsed, flat, {}), source_text=text,
                            sync_mode=SyncMode.GIT_UPSERT_ALL, datasource="oci-config", env=env, repo="acme/checkout",
                            branch="main", commit_sha=sha, file_path=file_path, secret_fields=secret_fields)


def _sync(reg, text="replicas: 3\n", env="production", rule=None, sha=SHA, **fields):
    sink = _sink(reg, rule, **fields)
    _write(sink, text, env=env, sha=sha)
    return sink.commit(env)


def _pull(reg, tag="production") -> dict[str, bytes]:
    digest = reg.tags[f"{NAME}:{tag}"]
    manifest = json.loads(reg.manifests[f"{NAME}@{digest}"])
    return artifact.read_layer(reg.blobs[artifact.layer_of(manifest)[0]])


def _manifest(reg, tag="production") -> dict:
    return json.loads(reg.manifests[f"{NAME}@{reg.tags[f'{NAME}:{tag}']}"])


# ── what is pushed ───────────────────────────────────────────────────────────

def test_a_sync_pushes_the_file_as_one_artifact_under_the_moving_and_the_immutable_tag(registry):
    digest = _sync(registry, "# kept\nreplicas: 3\n")

    assert _pull(registry) == {"values.yaml": b"# kept\nreplicas: 3\n"}        # the file as it is in Git, byte for byte
    assert registry.tags[f"{NAME}:production"] == digest
    assert registry.tags[f"{NAME}:production-a1b2c3d4e5f6"] == digest
    annotations = _manifest(registry)["annotations"]
    assert annotations["org.opencontainers.image.revision"] == f"main@sha1:{SHA}"
    assert annotations["io.vartrack.rule"] == "github/oci-config"
    assert annotations["io.vartrack.env"] == "production" and annotations["io.vartrack.tenant"] == "default"
    assert "created" not in json.dumps(annotations)         # the same files are the same digest, whenever they are pushed


def test_a_folder_is_a_folder_in_the_artifact(registry):
    _sync(registry, rule=_rule(destination_template="checkout/{env}"), base_path="config")
    assert list(_pull(registry)) == ["config/checkout/production/values.yaml"]


def test_the_same_files_are_the_same_digest_whenever_and_from_whatever_commit(registry):
    first = _sync(registry, sha="1" * 40)
    again = _sync(registry, sha="2" * 40)
    assert again is None                                           # nothing to push
    assert registry.tags[f"{NAME}:production"] == first
    assert f"{NAME}:production-222222222222" not in registry.tags   # no new immutable tag for an unchanged artifact


def test_an_unchanged_sync_pushes_nothing_and_says_written_zero(registry):
    _sync(registry)
    puts, uploads = len(registry.calls("PUT")), len(registry.calls("POST"))
    assert _sync(registry) is None
    assert len(registry.calls("PUT")) == puts and len(registry.calls("POST")) == uploads


def test_a_changed_file_moves_the_moving_tag_and_the_first_immutable_tag_still_pulls_the_old_content(registry):
    old = _sync(registry, "replicas: 3\n", sha="1" * 40)
    new = _sync(registry, "replicas: 5\n", sha="2" * 40)
    assert new != old
    assert _pull(registry) == {"values.yaml": b"replicas: 5\n"}
    assert _pull(registry, "production-111111111111") == {"values.yaml": b"replicas: 3\n"}


def test_the_immutable_tag_is_pushed_before_the_moving_one(registry):
    _sync(registry)
    tags = [path.rsplit("/", 1)[1] for path in registry.calls("PUT", "/manifests/")]
    assert tags == ["production-a1b2c3d4e5f6", "production"]


def test_an_immutable_tag_that_is_off_is_not_made(registry):
    _sync(registry, immutable_tag=False)
    assert set(registry.tags) == {f"{NAME}:production"}


def test_an_immutable_tag_that_names_another_artifact_is_never_moved(registry):
    first = _sync(registry, "replicas: 3\n")
    sink = _sink(registry)
    _write(sink, "replicas: 9\n")                    # the same commit, other content: the rule changed
    sink.commit("production")
    assert registry.tags[f"{NAME}:production-a1b2c3d4e5f6"] == first
    assert "never moved" in sink.notes["production"]


def test_one_changed_file_keeps_the_others(registry):
    sink = _sink(registry, _rule())
    _write(sink, "a: 1\n", file_path="a.yaml")
    _write(sink, "b: 1\n", file_path="b.yaml")
    sink.commit("production")
    again = _sink(registry, _rule())
    _write(again, "a: 2\n", file_path="a.yaml")
    again.commit("production")
    assert _pull(registry) == {"a.yaml": b"a: 2\n", "b.yaml": b"b: 1\n"}


def test_environments_are_tagged_apart_and_can_have_a_repository_each(registry):
    _sync(registry, "replicas: 3\n", env="production")
    _sync(registry, "replicas: 1\n", env="staging")
    assert _pull(registry, "production") == {"values.yaml": b"replicas: 3\n"}
    assert _pull(registry, "staging") == {"values.yaml": b"replicas: 1\n"}
    assert _manifest(registry, "staging")["annotations"]["io.vartrack.env"] == "staging"


def test_a_tag_template_and_a_repository_with_the_environment_in_them(registry):
    sink = OciSink(settings=Settings.of("oci", "oci-config", repository=f"{registry.address}/acme/{{env}}", insecure=True,
                                        tag_template="live"),
                   rule_config=_rule(), tenant_id="default")
    _write(sink, env="production")
    sink.commit("production")
    assert "acme/production:live" in registry.tags


def test_a_format_is_converted_when_the_rule_says_so(registry):
    _sync(registry, "replicas: 3\n", rule=_rule(file_format="json"))
    assert json.loads(_pull(registry)["values.json"]) == {"replicas": 3}


# ── what is refused ──────────────────────────────────────────────────────────

def test_a_file_with_a_secret_in_it_is_refused_before_anything_is_pushed(registry):
    sink = _sink(registry)
    with pytest.raises(ValueError, match="does not push a secret"):
        _write(sink, "password: hunter2\n", secret_fields={"password"})
    assert sink.commit("production") is None
    assert registry.tags == {} and registry.blobs == {}


def test_a_failed_sync_pushes_nothing(registry):
    sink = _sink(registry)
    _write(sink, "a: 1\n", file_path="a.yaml")
    sink.close()                                    # the sync failed before commit: nothing was kept
    assert registry.tags == {}


def test_two_files_of_one_sync_for_one_path_is_refused(registry):
    sink = _sink(registry)
    _write(sink, "a: 1\n", file_path="x/values.yaml")
    with pytest.raises(ValueError, match="both be written"):
        _write(sink, "a: 2\n", file_path="y/values.yaml")


@pytest.mark.parametrize("repository,why", [
    ("https://ghcr.io/acme/x", "has a scheme"),
    ("http://localhost:5000/x", "has a scheme"),
    ("vt:secret@ghcr.io/acme/x", "user info"),
    ("ghcr.io", "registry/path"),
    ("acme/x", "must start with the registry's host"),
    ("ghcr.io/Acme/X", "not registry/path"),
])
def test_a_repository_that_is_not_registry_slash_path_is_refused(repository, why):
    settings = Settings.of("oci", "oci-config", repository=repository)
    with pytest.raises(ValueError, match=why):
        OciSink(settings=settings, rule_config=_rule(), tenant_id="default")


def test_several_environments_sharing_one_tag_is_refused():
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x", tag_template="config")
    with pytest.raises(ValueError, match="all write one tag"):
        OciSink(settings=settings, rule_config=_rule(), tenant_id="default")
    OciSink(settings=Settings.of("oci", "oci-config", repository="ghcr.io/acme/x"), rule_config=_rule(),
            tenant_id="default")          # {env} in the tag, by default


def test_a_tag_that_could_be_an_immutable_one_or_is_not_a_tag_is_refused():
    for template in ("{env}-0123456789ab", "-bad", "a" * 129):
        settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x", tag_template=template)
        with pytest.raises(ValueError, match="tag"):
            OciSink(settings=settings, rule_config=_rule(branch_map={"main": "production"}), tenant_id="default")


def test_a_user_name_without_a_password_is_refused():
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x", username="vt")
    with pytest.raises(ValueError, match="no password"):
        OciSink(settings=settings, rule_config=_rule(), tenant_id="default")


def test_an_annotation_of_varTracks_is_refused():
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x", annotations={"io.vartrack.env": "x"})
    with pytest.raises(ValueError, match="varTrack's"):
        OciSink(settings=settings, rule_config=_rule(), tenant_id="default")


def test_a_folder_that_leaves_the_artifact_is_refused():
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x")
    for template in ("../x/{env}", "/abs/{env}"):
        with pytest.raises(ValueError, match="destination_template"):
            OciSink(settings=settings, rule_config=_rule(destination_template=template), tenant_id="default")


def test_two_rules_that_write_the_same_repository_and_tag_are_refused(monkeypatch):
    from app.pipeline import rule_layers

    mine, other = _rule(), {**_rule(), "repositories": ["acme/other"], "platform": "gitlab"}
    monkeypatch.setattr(rule_layers, "cue_rules", lambda bundle: [other])
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/x")
    monkeypatch.setattr("app.pipeline.sinks.settings.for_rule", lambda rule, datasource=None: settings)
    why = oci_rules.oci_problem(mine, settings=settings)
    assert "both write ghcr.io/acme/x:" in why and "github/oci-config" in why and "gitlab/oci-config" in why


# ── where it writes ──────────────────────────────────────────────────────────

def test_a_tenants_destinations_name_registry_repository_and_tag():
    settings = Settings.of("oci", "oci-config", repository="ghcr.io/acme/{tenant}-config")
    place = destination_of("oci-config", _rule(), "Acme", "production", settings=settings)
    assert place == "ghcr.io/acme/acme-config:production"


# ── what is read back ────────────────────────────────────────────────────────

def test_read_values_gives_back_the_keys_of_the_files_the_tag_holds(registry):
    _sync(registry, "replicas: 3\nimage:\n  tag: v1\n")
    sink = _sink(registry)
    assert sink.read_values(["replicas", "image.tag", "missing"], "oci-config", "production") == {
        "replicas": "3", "image.tag": "v1"}
    assert sink.read_values(["replicas"], "oci-config", "never-synced") == {}


def test_a_registry_that_cannot_be_read_is_not_an_empty_one(registry):
    _sync(registry)
    sink = _sink(registry)
    sink.strict_reads = True
    registry.script[("HEAD", "/v2/")] = [403]
    with pytest.raises(Exception):
        sink.read_values(["replicas"], "oci-config", "production")
    assert _sink(registry).read_values(["replicas"], "oci-config", "production") == {"replicas": "3"}


def test_a_tag_moved_by_hand_is_named_with_both_digests(registry):
    pushed = _sync(registry, "replicas: 3\n")
    other = artifact.build({"values.yaml": b"replicas: 99\n"}, {})
    registry.blobs[artifact.digest_of(artifact.EMPTY_CONFIG)] = artifact.EMPTY_CONFIG
    registry.blobs[other.layer_digest] = other.layer
    moved = registry.move_tag(NAME, "production", other.manifest)

    sink = _sink(registry)
    assert sink.drift_note("production") == (
        f"the tag production was moved outside varTrack (now {moved}, varTrack pushed {pushed})")
    assert sink.read_values(["replicas"], "oci-config", "production") == {"replicas": "99"}


def test_a_tag_moved_to_the_same_files_is_shown_and_not_counted(registry):
    _sync(registry, "replicas: 3\n")
    same = artifact.build({"values.yaml": b"replicas: 3\n"}, {"by": "hand"})
    registry.blobs[artifact.digest_of(artifact.EMPTY_CONFIG)] = artifact.EMPTY_CONFIG
    registry.blobs[same.layer_digest] = same.layer
    registry.move_tag(NAME, "production", same.manifest)
    (name, why), = _sink(registry).unmanaged("production")
    assert name == "tag production" and "moved outside varTrack" in why
    assert _sink(registry).read_values(["replicas"], "oci-config", "production") == {"replicas": "3"}


def test_nothing_is_said_about_a_tag_varTrack_pushed(registry):
    _sync(registry)
    assert _sink(registry).drift_note("production") == "" and _sink(registry).unmanaged("production") == []


# ── healing, pruning ─────────────────────────────────────────────────────────

def test_a_tag_moved_by_hand_is_put_back_on_the_artifact_varTrack_pushed_with_no_new_artifact(registry):
    pushed = _sync(registry, "replicas: 3\n")
    other = artifact.build({"values.yaml": b"replicas: 99\n", "extra.yaml": b"x: 1\n"}, {})
    registry.blobs[artifact.digest_of(artifact.EMPTY_CONFIG)] = artifact.EMPTY_CONFIG
    registry.blobs[other.layer_digest] = other.layer
    registry.move_tag(NAME, "production", other.manifest)
    blobs = set(registry.blobs)

    sink = _sink(registry)
    _write(sink, "replicas: 3\n", sha="9" * 40)             # the heal: Git's file again, from a later commit
    assert sink.commit("production") == pushed
    assert registry.tags[f"{NAME}:production"] == pushed and set(registry.blobs) == blobs
    assert "put back" in sink.notes["production"]
    assert f"{NAME}:production-999999999999" not in registry.tags


def test_a_tag_moved_by_hand_to_a_different_state_is_healed_from_what_varTrack_pushed_not_from_the_hand_edit(registry):
    sink = _sink(registry)
    _write(sink, "a: 1\n", file_path="a.yaml")
    _write(sink, "b: 1\n", file_path="b.yaml")
    sink.commit("production")
    other = artifact.build({"a.yaml": b"a: 1\n", "b.yaml": b"b: 1\n", "junk.yaml": b"j: 1\n"}, {})
    registry.blobs[artifact.digest_of(artifact.EMPTY_CONFIG)] = artifact.EMPTY_CONFIG
    registry.blobs[other.layer_digest] = other.layer
    registry.move_tag(NAME, "production", other.manifest)

    again = _sink(registry)
    _write(again, "a: 2\n", file_path="a.yaml")
    again.commit("production")
    assert _pull(registry) == {"a.yaml": b"a: 2\n", "b.yaml": b"b: 1\n"}      # the junk file is not carried over


def test_a_file_the_rule_no_longer_reads_is_left_out_of_the_next_artifact(registry):
    sink = _sink(registry)
    _write(sink, "a: 1\n", file_path="a.yaml")
    _write(sink, "b: 1\n", file_path="b.yaml")
    sink.commit("production")

    later = _sink(registry)
    assert later.delete_file_data("oci-config", "production", "b.yaml") == 1
    assert later.delete_file_data("oci-config", "production", "never-written.yaml") == 0
    _write(later, "a: 2\n", file_path="a.yaml")
    later.commit("production")
    assert _pull(registry) == {"a.yaml": b"a: 2\n"}


def test_a_file_not_under_the_rules_folder_is_never_removed_by_a_prune(registry):
    other = artifact.build({"elsewhere/keep.yaml": b"k: 1\n"}, {})
    registry.blobs[artifact.digest_of(artifact.EMPTY_CONFIG)] = artifact.EMPTY_CONFIG
    registry.blobs[other.layer_digest] = other.layer
    registry.move_tag(NAME, "production", other.manifest)
    sink = _sink(registry, rule=_rule(destination_template="mine"))
    _write(sink, "a: 1\n")
    sink.commit("production")
    assert _pull(registry) == {"elsewhere/keep.yaml": b"k: 1\n", "mine/values.yaml": b"a: 1\n"}


def test_the_password_is_sent_and_the_registry_that_wants_one_is_reached(monkeypatch):
    store = Redis()
    monkeypatch.setattr(ledger, "_redis", lambda: store)
    with FakeRegistry(("basic", "vt", "s3cr3t")) as reg:
        settings = Settings.of("oci", "oci-config", repository=f"{reg.address}/{NAME}", insecure=True, username="vt",
                               password="s3cr3t")
        sink = OciSink(settings=settings, rule_config=_rule(), tenant_id="default")
        _write(sink)
        assert sink.commit("production")
        assert f"{NAME}:production" in reg.tags
