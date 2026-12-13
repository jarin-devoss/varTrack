"""
app/pipeline/sinks/git.py
─────────────────────────
Git sink — registered as "git" by IFactory: varTrack commits files to a
repository that Argo CD, a Terraform pipeline or anything else reads.

A file is written as S3's and a Linux server's STRATEGY_FILE write it
(file_output): in its own format or the one file_format names, keeping types,
lists and, when nothing changed it, every byte. It goes to the folder
base_path/destination_template under the file's own name.

Nothing reaches the repository while the files are written: each is kept in
memory, and commit() makes one commit per environment once every file of the
sync has succeeded, so a watcher of the repository never sees half a change.
A file with a resolved secret in it is refused: a secret in Git stays in its
history.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.parsers import detector, formats
from app.pipeline import git_rules, repo_scope
from app.pipeline.sinks.base import BaseSink
from app.pipeline.sinks.file_output import file_output, target_format
from app.pipeline.sinks.labels import VarTrackLabels
from app.utils.enums.sync_mode import SyncMode
from app.utils.git.mirror import MirrorError, RepoMirrors, strip_userinfo
from app.utils.git.publish import Target, git_env, publish

if TYPE_CHECKING:
    from app.pipeline.sinks.settings import Settings

logger = logging.getLogger(__name__)

_AUTHOR = ("varTrack", "vartrack@localhost")
_FOLDER_KEY = "vartrack:git-folder:"
# every sink's mirrors lock together: two of one repository may be open at once
_LOCKS: dict[str, threading.Lock] = {}
_GUARD = threading.Lock()


class _Mirrors(RepoMirrors):
    """The bare mirrors the git sink reads its own repositories from, with the sink's own way to reach one."""

    def __init__(self, target: Target) -> None:
        from app.config import settings

        super().__init__(Path(settings.GIT_CACHE_DIR) / "sink")
        self._locks, self._guard = _LOCKS, _GUARD
        self._target = target

    def _env(self, url: str, token: str | None) -> dict[str, str]:  # type: ignore[override]
        return git_env(self._target)


class GitSink(BaseSink):
    object_name = "file"
    deferred_commit = True

    def __init__(
        self,
        *,
        name: str = "git",
        settings: "Settings | None" = None,
        rule_config: dict | None = None,
        tenant_id: str = "default",
        **_kwargs: Any,
    ) -> None:
        from app.pipeline.sinks.settings import Settings

        s = settings or Settings.of("git")
        rule = rule_config or {}
        if why := git_rules.git_problem(rule, settings=s):
            raise ValueError(why)
        self._settings = s
        self._rule = rule
        self._tenant_id = tenant_id
        self._url = str(s.get("url", ""))
        self._file_format = rule.get("file_format") or None
        self._xml_root = rule.get("xml_root_tag") or "config"
        self._staged: dict[str, dict[str, bytes | None]] = {}      # env -> {path: bytes, or None to delete}
        self._source: dict[str, tuple[str, str]] = {}             # env -> (repository, commit) it came from
        self._target_cache: Target | None = None
        self._mirrors_cache: _Mirrors | None = None
        self.notes: dict[str, str] = {}                           # env -> what its sync has to say

    @classmethod
    def prunes_files(cls, settings: Any, rule_config: dict) -> bool:
        return True

    def close(self) -> None:
        self._staged.clear()

    # ── writing ──────────────────────────────────────────────────────────────

    def refuse_secrets(self, secret_fields: "Collection[str]", file_path: str) -> None:
        if secret_fields:
            raise ValueError(f"{file_path} has secrets in it ({', '.join(sorted(secret_fields))}): the git sink does "
                             "not commit a secret, which would stay in the repository's history")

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
        self._source[env] = (repo, commit_sha)
        return {"written": len(flat_data)}

    def delete_file_data(self, datasource: str, env: str, file_path: str) -> int:
        """Delete, in the next commit, what was written for the source file *file_path* — unless someone else
        changed it since."""
        path = self._path(env, self._name_of(file_path)[0])
        tip = self._tip(env)
        if tip is None or self._mirrors().read(self._url, tip, path) is None:
            return 0
        if by := self._changed_by(tip, [path]):
            raise ValueError(f"{path} was {by}")
        self._staged.setdefault(env, {})[path] = None
        return 1

    def commit(self, env: str) -> str | None:
        """Commit what was kept for *env* and push it. The commit's id, or None when the repository already holds
        exactly this."""
        from app.pipeline.stage_sync import place_lock

        changes = self._staged.pop(env, None)
        if not changes:
            return None
        branch, push = git_rules.branches_of(self._settings, env)
        repo, sha = self._source.get(env) or next(iter(self._source.values()), ("", ""))
        message = git_rules.commit_message(self._settings, rule=git_rules.rule_name(self._rule),
                                           tenant_id=self._tenant_id, env=env, repo=repo, commit_sha=sha)
        s = self._settings
        author = (str(s.get("author_name", "") or _AUTHOR[0]), str(s.get("author_email", "") or _AUTHOR[1]))
        # one writer of a branch at a time, whatever folders they write: each push would refuse the next
        with place_lock(f"git:{strip_userinfo(self._url)}@{push}", f"{push} of {strip_userinfo(self._url)}"):
            made = publish(self._target(), branch=branch, push_branch=push, changes=changes, message=message,
                           author=author)
        self._note_moved(env)
        if made:
            logger.info("git: committed %s to %s of %s", made[:12], push, strip_userinfo(self._url))
        return made

    def _note_moved(self, env: str) -> None:
        """Say so when a changed destination_template left an older folder behind: it is not deleted."""
        from app.ui import ledger

        try:
            key = f"{_FOLDER_KEY}{self._tenant_id}:{git_rules.rule_name(self._rule)}:{env}"
            folder = self._folder(env)
            before = ledger._redis().get(key)
            before = before.decode() if isinstance(before, bytes) else before
            if before and before != folder:
                self.notes[env] = f"the files under {before} are left in place: the rule writes {folder} now"
            ledger._redis().set(key, folder)
        except Exception:
            logger.debug("git: the folder written for %s could not be recorded", env, exc_info=True)

    # ── reading ──────────────────────────────────────────────────────────────

    def read_values(self, keys: "Collection[str]", datasource: str, env: str) -> "dict[str, str]":
        """The values the branch written to holds, from the files the rule writes. Never raises unless strict."""
        if not keys:
            return {}
        try:
            stored = self._stored(env)
        except Exception as exc:
            return self._read_failed(exc, "GitSink.read_values")
        return {k: stored[k] for k in keys if k in stored}

    def drift_note(self, env: str) -> str:
        """Who changed the files last, when it was not varTrack."""
        tip = self._tip(env)
        if tip is None:
            return ""
        paths = [path for path, _, _ in self._files(env, tip)]
        return self._changed_by(tip, paths) if paths else ""

    def _stored(self, env: str) -> "dict[str, str]":
        tip = self._tip(env)
        if tip is None:
            return {}
        out: dict[str, str] = {}
        for path, fmt, family in self._files(env, tip):
            content = self._mirrors().read(self._url, tip, path)
            if content is None or fmt is None:
                continue
            flat = formats.stored_flat(content.decode("utf-8"), fmt, source_family=family, xml_root=self._xml_root)
            for key, value in flat.items():
                out.setdefault(key, value)      # a file the rule no longer reads never hides one it does
        return out

    def _files(self, env: str, tip: str) -> list[tuple[str, "formats.Format | None", str | None]]:
        """(path, format, source family) of the files this rule writes for *env*: those it reads now, then others
        it committed to the folder before."""
        sources = sorted(repo_scope.files_of(self._rule, env) or [])
        found: list[tuple[str, formats.Format | None, str | None]] = []
        family: str | None = None
        for source in sources:
            name, fmt, family = self._name_of(source)
            found.append((self._path(env, name), fmt, family))
        now = {path for path, _, _ in found}
        for path in self._mirrors().written_by(self._url, tip, self._folder(env), self._trailers()):
            if path not in now:
                found.append((path, formats.format_named_by(path), family))
        return found

    def _changed_by(self, tip: str, paths: list[str]) -> str:
        last = self._mirrors().last_commit(self._url, tip, paths)
        if last is None:
            return ""
        commit, author, message = last
        if all(line in message.splitlines() for line in self._trailers()):
            return ""
        return f"last changed by {author} in {commit[:7]}, not by varTrack"

    # ── where ────────────────────────────────────────────────────────────────

    def _trailers(self) -> list[str]:
        return [f"Vartrack-Rule: {git_rules.rule_name(self._rule)}", f"Vartrack-Tenant: {self._tenant_id}"]

    def _folder(self, env: str) -> str:
        return git_rules.folder_of(self._settings, self._rule, self._tenant_id, env)

    def _path(self, env: str, name: str) -> str:
        return f"{self._folder(env)}/{git_rules.inside(name, 'file name')}"

    def _name_of(self, source: str) -> tuple[str, "formats.Format", str]:
        """(name, format, source family) a source file is written as."""
        fmt, keep, family = target_format(file_path=source, source_text="", file_format=self._file_format)
        if detector.detect(source) == "sniff":
            family = "yaml"
        name = Path(source).name if fmt == keep else Path(source).stem + fmt.suffix
        return name, fmt, family

    def _target(self) -> Target:
        if self._target_cache is None:
            token = self._settings.secret("token")
            if not token:
                raise ValueError(f"git datasource {self._settings.name}: its token is empty")
            self._target_cache = Target(url=self._url, token=token,
                                        insecure=self._settings.get("insecure_skip_verify") is True,
                                        timeout=self._settings.seconds("timeout") or 300)
        return self._target_cache

    def _mirrors(self) -> _Mirrors:
        if self._mirrors_cache is None:
            self._mirrors_cache = _Mirrors(self._target())
        return self._mirrors_cache

    def _tip(self, env: str) -> str | None:
        """The commit of the branch written to (the branch read, before the first write to push_branch), in the
        mirror; None when neither exists."""
        branch, push = git_rules.branches_of(self._settings, env)
        mirrors, token = self._mirrors(), self._target().token
        for name in dict.fromkeys((push, branch)):
            try:
                sha = mirrors.resolve(self._url, token, f"refs/heads/{name}")
            except MirrorError as exc:
                if "not found in" in str(exc):
                    continue
                raise
            mirrors.ensure(self._url, token)
            if not mirrors.has_commit(self._url, sha):
                mirrors.fetch(self._url, token, sha=sha)
            return sha
        return None
