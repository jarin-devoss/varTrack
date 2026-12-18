"""
app/pipeline/sinks/oci.py
─────────────────────────
OCI sink — registered as "oci" by IFactory: varTrack pushes the files of a rule's environment to a registry as one
artifact, tagged per environment, for Flux's OCIRepository or an Argo CD source with an oci:// repoURL.

A file is written as the git sink writes one (file_output): in its own format or the one file_format names, keeping
types, lists and, when nothing changed it, every byte. It goes to base_path/destination_template under the file's own
name, inside the artifact.

Nothing reaches the registry while the files are written: each is kept in memory, and commit() pushes once per
environment, after every file of the sync has succeeded. The artifact is built to be the same for the same files (see
app/utils/oci/artifact.py), so a sync that changes no file pushes nothing, and a sync of one changed file keeps the
others: they come from the artifact the tag holds. The immutable tag, "<tag>-<12 hex of the commit>", is pushed before
the moving one, so a cluster that follows the moving tag never reads a digest that has no immutable name.

A file with a resolved secret in it is refused: an old digest stays pullable after a later push takes the secret out.
varTrack deletes no tag and no manifest: keeping the registry tidy is its lifecycle policy's job.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.parsers import detector, formats
from app.pipeline import oci_rules, repo_scope
from app.pipeline.sinks.base import BaseSink
from app.pipeline.sinks.file_output import file_output, target_format
from app.pipeline.sinks.labels import VarTrackLabels
from app.utils.enums.sync_mode import SyncMode
from app.utils.git.mirror import strip_userinfo
from app.utils.oci import OciClient, OciNotFound, artifact

if TYPE_CHECKING:
    from app.pipeline.sinks.settings import Settings

logger = logging.getLogger(__name__)

_DIGEST_KEY = "vt:oci-digest:"
_REVISION = "org.opencontainers.image.revision"
_SOURCE = "org.opencontainers.image.source"
# what a manifest says about the commit that made it: two commits that leave the files alone are the same artifact
_ABOUT_THE_COMMIT = (_REVISION, _SOURCE)


class OciSink(BaseSink):
    object_name = "file"
    deferred_commit = True

    def __init__(
        self,
        *,
        name: str = "oci",
        settings: "Settings | None" = None,
        rule_config: dict | None = None,
        tenant_id: str = "default",
        **_kwargs: Any,
    ) -> None:
        from app.pipeline.sinks.settings import Settings

        s = settings or Settings.of("oci")
        rule = rule_config or {}
        if why := oci_rules.oci_problem(rule, settings=s):
            raise ValueError(why)
        self._settings = s
        self._rule = rule
        self._tenant_id = tenant_id
        self._file_format = rule.get("file_format") or None
        self._xml_root = rule.get("xml_root_tag") or "config"
        self._staged: dict[str, dict[str, bytes | None]] = {}      # env -> {path: bytes, or None to delete}
        self._source: dict[str, tuple[str, str, str]] = {}        # env -> (repository, branch, commit) it came from
        self._clients: dict[tuple[str, str], OciClient] = {}
        self._read: dict[tuple[str, str], dict[str, bytes]] = {}  # (place, digest) -> the files of that artifact
        self.notes: dict[str, str] = {}                           # env -> what its sync has to say

    @classmethod
    def prunes_files(cls, settings: Any, rule_config: dict) -> bool:
        return True

    def close(self) -> None:
        self._staged.clear()
        self._read.clear()

    # ── writing ──────────────────────────────────────────────────────────────

    def refuse_secrets(self, secret_fields: "Collection[str]", file_path: str) -> None:
        if secret_fields:
            raise ValueError(f"{file_path} has secrets in it ({', '.join(sorted(secret_fields))}): the oci sink does "
                             "not push a secret, which an old digest would keep readable in the registry")

    def _write(
        self,
        *,
        flat_data: dict[str, str],
        sync_mode: SyncMode,
        datasource: str,
        env: str,
        repo: str,
        branch: str,
        commit_sha: str,
        file_path: str,
        labels: VarTrackLabels,
        total_sources: int,
        data: Any = None,
        source_text: str = "",
    ) -> dict[str, Any]:
        out = file_output(source_text=source_text, file_path=file_path, data=data, flat_data=flat_data,
                          file_format=self._file_format, xml_root=self._xml_root)
        path = self._path(env, out.name)
        staged = self._staged.setdefault(env, {})
        if staged.get(path) not in (None, out.content):
            raise ValueError(f"two files of this sync would both be written to {path}")
        staged[path] = out.content
        self._source[env] = (repo, branch, commit_sha)
        return {"written": len(flat_data)}

    def delete_file_data(self, datasource: str, env: str, file_path: str) -> int:
        """Leave, in the next artifact, the file written for the source file *file_path* out."""
        path = self._path(env, self._name_of(file_path)[0])
        current, _ = self._held(env)
        if path not in current:
            return 0
        self._staged.setdefault(env, {})[path] = None
        return 1

    def commit(self, env: str) -> str | None:
        """Push what was kept for *env*. The digest pushed, or None when the tag already holds exactly this."""
        changes = self._staged.pop(env, None)
        if not changes:
            return None
        client, registry, name, tag = self._where(env)
        recorded = self._recorded(env)
        tag_digest = client.head_manifest(tag)
        files, _ = self._held(env, (tag_digest, recorded))
        for path, content in changes.items():
            if content is None:
                files.pop(path, None)
            else:
                files[path] = content
        built = artifact.build(files, self._annotations(env))
        wanted = json.loads(built.manifest)

        if tag_digest is not None:
            present, _, _ = client.get_manifest(tag_digest)
            if _same(present, wanted):
                self._record(env, tag_digest)
                return None
        if recorded and tag_digest != recorded:
            put_back = self._put_back(client, tag, recorded, wanted)
            if put_back:
                self._record(env, recorded)
                self.notes[env] = (f"the tag {tag} was moved outside varTrack: put back on the artifact varTrack "
                                   f"pushed, oci://{registry}/{name}@{recorded}")
                return recorded

        client.push_blob(artifact.EMPTY_CONFIG)
        client.push_blob(built.layer)
        s = self._settings
        if s.get("immutable_tag", True):
            fixed = oci_rules.immutable_tag(tag, self._source_of(env)[2] or built.digest[7:])
            held = client.head_manifest(fixed)
            if held is None:
                client.put_manifest(fixed, built.manifest)
            elif held != built.digest:
                self.notes[env] = f"the tag {fixed} already names another artifact: it is never moved"
        client.put_manifest(tag, built.manifest)
        self._record(env, built.digest)
        pushed = f"pushed oci://{registry}/{name}@{built.digest}"
        self.notes[env] = "; ".join(n for n in (self.notes.get(env), pushed) if n)
        logger.info("oci: %s", pushed)
        return built.digest

    def _put_back(self, client: OciClient, tag: str, digest: str, wanted: dict) -> bool:
        """Point *tag* at the artifact varTrack pushed before (*digest*) when it holds what is wanted now: no new
        artifact is built."""
        try:
            old, raw, _ = client.get_manifest(digest)
        except OciNotFound:
            return False
        if not _same(old, wanted):
            return False
        client.put_manifest(tag, raw)
        return True

    # ── reading ──────────────────────────────────────────────────────────────

    def read_values(self, keys: "Collection[str]", datasource: str, env: str) -> "dict[str, str]":
        """The values the artifact the tag holds has, from the files the rule writes. Never raises unless strict."""
        if not keys:
            return {}
        try:
            stored = self._stored(env)
        except Exception as exc:
            return self._read_failed(exc, "OciSink.read_values")
        return {k: stored[k] for k in keys if k in stored}

    def drift_note(self, env: str) -> str:
        """Who moved the tag, when it was not varTrack."""
        return self._moved(env)

    def unmanaged(self, env: str, keys: Collection[str] = ()) -> list[tuple[str, str]]:
        """A tag moved outside varTrack to an artifact with the files varTrack wants: no key differs, but the tag is
        not the one varTrack pushed. Shown, never counted."""
        try:
            moved = self._moved(env)
        except Exception:
            logger.debug("oci: the tag of %s could not be read", env, exc_info=True)
            return []
        return [(f"tag {self._where(env)[3]}", moved)] if moved else []

    def _moved(self, env: str) -> str:
        recorded = self._recorded(env)
        if not recorded:
            return ""
        client, _, _, tag = self._where(env)
        now = client.head_manifest(tag)
        if now is None or now == recorded:
            return ""
        return f"the tag {tag} was moved outside varTrack (now {now}, varTrack pushed {recorded})"

    def _stored(self, env: str) -> "dict[str, str]":
        client, _, _, tag = self._where(env)
        digest = client.head_manifest(tag)
        if digest is None:
            return {}
        files, family = self._files_of(client, env, digest)
        out: dict[str, str] = {}
        for path, fmt, family in self._known(env, files, family):
            content = files.get(path)
            if content is None or fmt is None:
                continue
            flat = formats.stored_flat(content.decode("utf-8"), fmt, source_family=family, xml_root=self._xml_root)
            for key, value in flat.items():
                out.setdefault(key, value)      # a file the rule no longer reads never hides one it does
        return out

    def _known(self, env: str, files: dict[str, bytes], family: str | None):
        """(path, format, source family) of the files this rule writes for *env*: those it reads now, then others the
        artifact holds in its folder."""
        sources = sorted(repo_scope.files_of(self._rule, env) or [])
        found: list[tuple[str, formats.Format | None, str | None]] = []
        for source in sources:
            name, fmt, family = self._name_of(source)
            found.append((self._path(env, name), fmt, family))
        now = {path for path, _, _ in found}
        folder = self._folder(env)
        for path in sorted(files):
            if path not in now and (not folder or path.startswith(folder + "/")):
                found.append((path, formats.format_named_by(path), family))
        return found

    def _files_of(self, client: OciClient, env: str, digest: str) -> tuple[dict[str, bytes], str | None]:
        """The files of the artifact *digest* names (kept for the rest of this sync), and no source family."""
        place = "/".join(self._where(env)[1:3])
        if (place, digest) not in self._read:
            manifest, _, _ = client.get_manifest(digest)
            layer, _ = artifact.layer_of(manifest)
            self._read[(place, digest)] = artifact.read_layer(client.get_blob(layer))
        return dict(self._read[(place, digest)]), None

    def _held(self, env: str, known: "tuple[str | None, str | None] | None" = None
              ) -> tuple[dict[str, bytes], str | None]:
        """(the files the next artifact starts from, the digest they came from): what the tag holds, or, when someone
        moved the tag, what varTrack pushed last, so that the next artifact is varTrack's own. *known* is the tag's
        digest and the recorded one, when the caller has read them."""
        client, _, _, tag = self._where(env)
        tag_digest, recorded = known if known is not None else (client.head_manifest(tag), self._recorded(env))
        start = tag_digest
        if recorded and tag_digest != recorded:
            try:
                client.get_manifest(recorded)
                start = recorded
            except OciNotFound:
                start = tag_digest
        if start is None:
            return {}, None
        return self._files_of(client, env, start)[0], start

    # ── where ────────────────────────────────────────────────────────────────

    def _where(self, env: str) -> tuple[OciClient, str, str, str]:
        """(the registry's client, the registry, the repository, the moving tag) of *env*."""
        s = self._settings
        registry, name = oci_rules.repository_of(s, self._tenant_id, env)
        tag = oci_rules.tag_of(s, self._tenant_id, env)
        if (registry, name) not in self._clients:
            self._clients[(registry, name)] = OciClient(
                registry, name, username=str(s.get("username", "") or ""), password=s.secret("password") or "",
                insecure=s.get("insecure") is True, timeout=float(s.seconds("timeout") or 60))
        return self._clients[(registry, name)], registry, name, tag

    def _folder(self, env: str) -> str:
        return oci_rules.folder_of(self._settings, self._rule, self._tenant_id, env)

    def _path(self, env: str, name: str) -> str:
        folder = self._folder(env)
        return f"{folder}/{oci_rules.inside(name, 'file name')}" if folder else oci_rules.inside(name, "file name")

    def _name_of(self, source: str) -> tuple[str, "formats.Format", str]:
        """(name, format, source family) a source file is written as."""
        fmt, keep, family = target_format(file_path=source, source_text="", file_format=self._file_format)
        if detector.detect(source) == "sniff":
            family = "yaml"
        name = Path(source).name if fmt == keep else Path(source).stem + fmt.suffix
        return name, fmt, family

    def _source_of(self, env: str) -> tuple[str, str, str]:
        return self._source.get(env) or next(iter(self._source.values()), ("", "", ""))

    def _annotations(self, env: str) -> dict[str, str]:
        repo, branch, sha = self._source_of(env)
        said = {
            _SOURCE: strip_userinfo(repo) if "://" in repo else repo,
            _REVISION: f"{branch}@sha1:{sha}",
            "io.vartrack.rule": oci_rules.rule_name(self._rule),
            "io.vartrack.env": env,
            "io.vartrack.tenant": self._tenant_id,
        }
        return {**oci_rules.annotations_of(self._settings), **{k: v for k, v in said.items() if v}}

    # ── what varTrack pushed last ─────────────────────────────────────────────

    def _key(self, env: str) -> str:
        return f"{_DIGEST_KEY}{self._tenant_id}:{oci_rules.rule_name(self._rule)}:{env}"

    def _recorded(self, env: str) -> str | None:
        from app.ui import ledger

        try:
            value = ledger._redis().get(self._key(env))
        except Exception:
            logger.debug("oci: the digest pushed for %s could not be read", env, exc_info=True)
            return None
        return (value.decode() if isinstance(value, bytes) else value) or None

    def _record(self, env: str, digest: str) -> None:
        from app.ui import ledger

        try:
            ledger._redis().set(self._key(env), digest)
        except Exception:
            logger.debug("oci: the digest pushed for %s could not be recorded", env, exc_info=True)


def _same(present: dict, wanted: dict) -> bool:
    """Whether the manifest *present* is the artifact *wanted* describes: the same files and the same annotations, not
    counting what they say about the commit (two commits that leave the files alone are one artifact)."""
    def about(manifest: dict) -> tuple:
        notes = {k: v for k, v in (manifest.get("annotations") or {}).items() if k not in _ABOUT_THE_COMMIT}
        return manifest.get("artifactType"), [layer.get("digest") for layer in manifest.get("layers") or []], notes

    return about(present) == about(wanted)
