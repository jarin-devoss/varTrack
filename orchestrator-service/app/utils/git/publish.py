"""
app/utils/git/publish.py
────────────────────────
One commit to a branch of a repository: what the git sink writes with.

publish() clones the branch (one commit deep) into a new temporary directory,
puts the files into the index, commits and pushes without force, and removes
the directory. Nothing is checked out: a file is stored as the bytes given
(no line-ending or filter rewrites them), no hook runs, and no symlink of the
repository is followed. A push refused because the branch moved is made again
on the new tip; every other refusal is final and says why.

The token goes to git through its environment as an HTTP header for the
repository's own URL, never in the URL or on the command line.
"""
from __future__ import annotations

import base64
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Mapping

logger = logging.getLogger(__name__)

ATTEMPTS = 5
PAUSE_SECONDS = 0.5           # doubled after every refused push
_MOVED = ("(fetch first)", "(non-fast-forward)", "cannot lock ref", "(stale info)")
_FILE_MODES = ("100644", "100755")


class PublishError(RuntimeError):
    """The commit did not reach the repository. ``str()`` holds what git printed, never a credential, for the log;
    ``told`` is what a person is shown."""

    def __init__(self, message: str, told: str = "") -> None:
        super().__init__(message)
        self.told = told or message


@dataclass(frozen=True)
class Target:
    url: str
    token: str | None
    insecure: bool = False       # plain http, and no certificate check
    timeout: int = 300


def git_env(target: Target) -> dict[str, str]:
    """The environment git runs in for *target*: the operator's, with no credential helper (no other credential
    may stand in for the token), no hooks and no redirect, and the token for this URL only."""
    config = [("credential.helper", ""), ("core.hooksPath", os.devnull), ("http.followRedirects", "false")]
    if target.token and target.url.startswith(("https://", "http://")):
        basic = base64.b64encode(f"oauth2:{target.token}".encode()).decode()
        config.append((f"http.{target.url}.extraHeader", f"Authorization: Basic {basic}"))
    if target.insecure:
        config.append(("http.sslVerify", "false"))
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(config)),
    }
    for i, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _masked(text: str, target: Target) -> str:
    if target.token:
        text = text.replace(target.token, "***")
    return text


def _git(target: Target, args: list[str], *, env: dict[str, str], cwd: str | None = None, data: bytes | None = None,
         check: bool = True) -> subprocess.CompletedProcess:
    verb = next((a for a in args if not a.startswith("-")), "command")
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True, env=env, timeout=target.timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError(f"git {verb} could not run: {type(exc).__name__}") from None
    if check and proc.returncode != 0:
        said = _masked(proc.stderr.decode(errors="replace").strip(), target)
        raise PublishError(f"git {verb} failed: {said}", told=f"git {verb} failed")
    return proc


def _has_branch(target: Target, branch: str, env: dict[str, str]) -> bool:
    proc = _git(target, ["ls-remote", "--exit-code", "--", target.url, f"refs/heads/{branch}"], env=env, check=False)
    if proc.returncode not in (0, 2):              # 2: the repository answered, and has no such ref
        raise PublishError(f"git ls-remote failed: {_masked(proc.stderr.decode(errors='replace').strip(), target)}",
                           told="git ls-remote failed")
    return proc.returncode == 0


def _entries(target: Target, paths: list[str], repo: str, env: dict[str, str]) -> dict[str, tuple[str, str]]:
    """{path: (mode, type)} of those of *paths* the tip of the clone holds."""
    out = _git(target, ["ls-tree", "-z", "HEAD", "--", *paths], env=env, cwd=repo).stdout.decode(errors="surrogateescape")
    found: dict[str, tuple[str, str]] = {}
    for line in out.split("\0"):
        head, tab, path = line.partition("\t")
        if tab:
            mode, kind = head.split()[:2]
            found[path] = (mode, kind)
    return found


def _commit(target: Target, changes: Mapping[str, bytes | None], message: str, repo: str,
            env: dict[str, str]) -> str | None:
    """The commit that makes *changes* on the tip of the clone, or None when they change nothing."""
    _git(target, ["read-tree", "HEAD"], env=env, cwd=repo)
    for path, content in changes.items():
        parts = path.split("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts))]
        held = {}
        for one in [*prefixes, path]:
            held.update(_entries(target, [one], repo, env))
        for prefix in prefixes:
            if prefix in held and held[prefix][1] != "tree":
                what = "a symbolic link" if held[prefix][0] == "120000" else "not a directory"
                raise PublishError(f"{path} cannot be written: {prefix} in the repository is {what}")
        mode = held.get(path, ("100644", "blob"))[0]
        if path in held and mode not in _FILE_MODES:
            what = {"120000": "a symbolic link", "160000": "a submodule", "040000": "a directory"}.get(mode, mode)
            raise PublishError(f"{path} cannot be written: it is {what} in the repository")
        if content is None:
            if path in held:
                _git(target, ["update-index", "--force-remove", "--", path], env=env, cwd=repo)
            continue
        blob = _git(target, ["hash-object", "-w", "--stdin", "--no-filters"], env=env, cwd=repo,
                    data=content).stdout.decode().strip()
        _git(target, ["update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}"], env=env, cwd=repo)

    tree = _git(target, ["write-tree"], env=env, cwd=repo).stdout.decode().strip()
    if tree == _git(target, ["rev-parse", "HEAD^{tree}"], env=env, cwd=repo).stdout.decode().strip():
        return None
    return _git(target, ["commit-tree", tree, "-p", "HEAD", "-F", "-"], env=env, cwd=repo,
                data=message.encode()).stdout.decode().strip()


def _why(said: str) -> str:
    """What a refused push was refused for, from what git and the server said."""
    text = said.lower()
    if "protected branch" in text or "gh006" in text:
        return "the branch is protected"
    if "signature" in text or "signed commit" in text:
        return "the branch requires signed commits"
    if "403" in text or "permission" in text or "denied" in text or "unauthorized" in text:
        return "the token may not write to this repository"
    if "hook declined" in text:
        return "a hook on the server declined the push"
    return "the push was rejected"


def publish(target: Target, *, branch: str, push_branch: str, changes: Mapping[str, bytes | None], message: str,
            author: tuple[str, str]) -> str | None:
    """
    Commit *changes* ({path in the repository: its bytes, or None to delete it}) and push it to *push_branch*,
    which is created from *branch* when it is missing. Returns the new commit's id, or None when the branch
    already holds exactly this: then there is no commit. PublishError otherwise.
    """
    name, email = author
    env = {**git_env(target), "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    for attempt in range(ATTEMPTS):
        base = push_branch if push_branch != branch and _has_branch(target, push_branch, env) else branch
        tmp = tempfile.mkdtemp(prefix="vt_publish_")
        try:
            repo = os.path.join(tmp, "repo")
            _git(target, ["clone", "--quiet", "--depth", "1", "--no-checkout", "--single-branch", "--branch", base,
                          "--", target.url, repo], env=env)
            commit = _commit(target, changes, message, repo, env)
            if commit is None:
                return None
            push = _git(target, ["push", "--porcelain", "origin", f"{commit}:refs/heads/{push_branch}"],
                        env=env, cwd=repo, check=False)
            if push.returncode == 0:
                return commit
            said = _masked((push.stdout + push.stderr).decode(errors="replace").strip(), target)
            if not any(mark in said for mark in _MOVED):
                raise PublishError(f"{_why(said)} ({push_branch}): {said[-600:]}", told=f"{_why(said)} ({push_branch})")
            logger.info("publish: %s moved while it was written (attempt %d of %d)", push_branch, attempt + 1, ATTEMPTS)
        finally:
            _remove(tmp)
        if attempt + 1 < ATTEMPTS:
            time.sleep(PAUSE_SECONDS * 2 ** attempt)
    raise PublishError(f"{push_branch} kept moving: {ATTEMPTS} pushes were rejected, nothing was written")


def _remove(path: str) -> None:
    """Delete a clone. Git writes its objects read-only, which Windows will not delete until the flag is cleared."""
    def _writable_then_retry(func, failed_path, _exc):
        try:
            os.chmod(failed_path, stat.S_IWRITE)
            func(failed_path)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_writable_then_retry)
