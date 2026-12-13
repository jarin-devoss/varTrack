"""
app/pipeline/git_extractor.py
──────────────────────────────
Reads file content from git, at an exact commit.

Architecture:
  - RepoMirrors     → one bare mirror per repository on disk
                      (app/utils/git/mirror.py)
  - GitExtractor    → reads files from a mirror by commit, exposing the API
                      that file_collector.py and sync_all_task need

Key methods:

  extract_file(repo_url, ref, file_path, *, token, revision)
      Fetch a single file's content as a string.  Returns None if the file
      doesn't exist at that commit.  Used by file_collector for the file a
      rule names (file_name, or each path of file_path_map).

  get_commit_sha(repo_url, branch, *, token)
      Return the current HEAD SHA for a branch without cloning anything.
      Used by sync_all_task to synthesise a push payload.

Which commit is read:
  A sync is recorded under the commit it applies (the newest of the pushed
  branch, or the pushed one: pipeline/newest_commit.py), so it reads that
  commit: pass it as *revision*.  Without one (a branch or tag asked for by
  name: the web UI, the CLI, presets) *ref* is resolved to a commit first.
  Either way the commit is fetched into the mirror if it is not there yet, and
  the file is read from the commit, never from a branch that may have moved.

Path traversal protection:
  A path that is absolute, has a backslash or climbs with '..' is refused
  (clean_path); git is then asked for that path inside the commit.

Token handling:
  Credentials must never appear in log messages or exception strings.
  - the token goes to git through its environment (mirror.py), never in the
    URL or on the command line, and is scrubbed from git's error text
  - All log calls use the repo_url given, which carries no token
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Optional

from app.dependencies import SourceUnavailable
from app.utils.git.mirror import RepoMirrors, clean_path, get_default_mirrors, is_commit_sha

logger = logging.getLogger(__name__)


def _obs_git(outcome: str, elapsed: float) -> None:
    """Fire-and-forget git fetch duration metric."""
    try:
        from app.monitoring import get_metrics
        m = get_metrics()
        if m:
            m.observe_git_fetch(outcome, elapsed)
    except Exception:
        pass


def _decode(raw: bytes) -> str:
    """
    Decode file bytes, detecting BOM-prefixed encodings first.

    Inspects the BOM to pick the correct codec (UTF-32, UTF-16, UTF-8 with BOM,
    or plain UTF-8), then decodes.  Only falls back to errors='replace' for
    genuinely unknown-encoding files.
    """
    # UTF-32 BOM must be checked before UTF-16 (its 4-byte BOM starts with the
    # same 2 bytes as the UTF-16 BOM).
    if raw.startswith((b'\x00\x00\xfe\xff', b'\xff\xfe\x00\x00')):
        return raw.decode('utf-32')
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16')
    # UTF-8 (with or without BOM)
    if raw.startswith(b'\xef\xbb\xbf'):
        return raw[3:].decode('utf-8')
    return raw.decode('utf-8', errors='replace')


def _head_key(repo_url: str, branch: str) -> str:
    """Where a branch's head is remembered: by the repository's address without a token, so tenants share nothing."""
    return "sha:" + hashlib.sha256(f"{repo_url}:{branch}".encode()).hexdigest()[:24]


class GitExtractor:
    """
    Read files from git repositories, at a commit, through a bare mirror.

    Usage::

        extractor = GitExtractor()
        content = extractor.extract_file(
            "https://github.com/acme/config",
            "refs/heads/main",
            "services/payments/config.yaml",
            revision="a1b2c3…",       # the commit the sync applies
        )
    """

    # ── Public API ────────────────────────────────────────────────────────────

    def extract_file(
        self,
        repo_url: str,
        ref: str,
        file_path: str,
        *,
        token: Optional[str] = None,
        revision: Optional[str] = None,
    ) -> Optional[str]:
        """
        Return the content of *file_path* at a commit as a UTF-8 string.

        Returns None if the file doesn't exist at that commit (deleted, never
        committed). Raises SourceUnavailable when the repository or the ref
        can't be reached or read: that is not the same answer as "not there".

        Parameters
        ----------
        repo_url  : clone URL, without credentials
        ref       : full git ref ("refs/heads/main", "refs/tags/v1") or a short
                    branch or tag name; resolved to a commit unless *revision*
                    is given
        file_path : relative path inside the repo, e.g. "config/prod.yaml"
        token     : optional OAuth2 / PAT for private repos
        revision  : the commit to read (a full commit id), when it is known
        """
        _t0 = time.perf_counter()
        try:
            clean_path(file_path)
        except ValueError:
            logger.warning(
                "git_extractor: path traversal attempt path=%r repo=%s",
                file_path, repo_url,
            )
            return None
        try:
            mirrors, sha = self._commit(repo_url, ref, token, revision)
        except Exception as exc:
            logger.exception("git_extractor: clone/fetch failed repo=%s ref=%s", repo_url, ref)
            _obs_git("error", time.perf_counter() - _t0)
            raise SourceUnavailable(f"cannot read {repo_url} at {ref}: {exc}", what=repo_url) from None

        try:
            raw = mirrors.read(repo_url, sha, file_path)
        except Exception:
            # Raise instead of returning None: None is indistinguishable from
            # "file was deleted", which (with prune enabled) would cause all keys
            # from this file to be pruned even though the file exists but could
            # not be read.  Raising lets file_collector skip ETL safely.
            logger.exception("git_extractor: read failed path=%s repo=%s", file_path, repo_url)
            raise

        if raw is None:
            logger.debug(
                "git_extractor: file not found path=%s repo=%s commit=%s",
                file_path, repo_url, sha,
            )
            return None
        content = _decode(raw)
        logger.debug(
            "git_extractor: fetched path=%s sha=%s bytes=%d",
            file_path, sha, len(raw),
        )
        _obs_git("ok", time.perf_counter() - _t0)
        return content

    def get_commit_sha(
        self,
        repo_url: str,
        branch: str,
        *,
        token: Optional[str] = None,
        fresh: bool = False,
    ) -> str:
        """
        Return the current HEAD commit SHA for *branch*.

        Used by sync_all_task and the web UI to synthesise a push payload.
        Asks the remote (`git ls-remote`): nothing is cloned or fetched.

        Parameters
        ----------
        repo_url : clone URL
        branch   : short branch name, e.g. "main"
        fresh    : ask the remote even when the head was asked for in the last two minutes. Self-heal
                   can take the remembered head; a Sync someone presses after a push cannot, or it would
                   sync the commit from before their push. What it reads is remembered for the others.

        Returns
        -------
        str — 40-character hex SHA

        Raises
        ------
        RuntimeError — if the repo is unreachable or the branch doesn't exist
        """
        ref = f"refs/heads/{branch}"

        # Fast path: check Redis cache first (TTL=120s).
        from app.utils.redis_cache import get_cache as _get_cache
        _cache_key = _head_key(repo_url, branch)
        _rc = _get_cache()
        if _rc is not None and not fresh:
            cached = _rc.get(_cache_key)
            if cached:
                logger.debug("git_extractor: sha cache hit repo=%s branch=%s sha=%s",
                             repo_url, branch, cached)
                return cached

        try:
            sha = get_default_mirrors().resolve(repo_url, token, ref)
            logger.debug("git_extractor: sha=%s repo=%s branch=%s", sha, repo_url, branch)
            if _rc is not None:
                _rc.set(_cache_key, sha, ttl=120)
            return sha
        except Exception:
            # raise from None keeps git's own error text, which names only the
            # token-free URL, out of the exception chain.
            raise RuntimeError(
                f"get_commit_sha failed for {repo_url}@{branch}"
            ) from None

    def get_heads(self, repo_url: str, *, token: Optional[str] = None) -> dict[str, str]:
        """{branch: newest commit} of every branch, asked of the remote with one command. Each answer is remembered
        for get_commit_sha. Raises MirrorError when the remote cannot be asked."""
        heads = get_default_mirrors().heads(repo_url, token)
        from app.utils.redis_cache import get_cache as _get_cache
        if (cache := _get_cache()) is not None:
            for branch, sha in heads.items():
                cache.set(_head_key(repo_url, branch), sha, ttl=120)
        return heads

    # ── Internals ─────────────────────────────────────────────────────────────

    @staticmethod
    def _commit(
        repo_url: str, ref: str, token: Optional[str], revision: Optional[str],
    ) -> tuple[RepoMirrors, str]:
        """The mirror of *repo_url* and the commit to read, which is in it: the
        revision when it is a commit id, else what *ref* points to now; fetched
        into the mirror when it is not there yet."""
        mirrors = get_default_mirrors()
        sha = revision if is_commit_sha(revision) else mirrors.resolve(repo_url, token, ref)
        mirrors.ensure(repo_url, token)
        if not mirrors.has_commit(repo_url, sha):
            mirrors.fetch(repo_url, token, sha=sha, ref=ref)
        return mirrors, sha
