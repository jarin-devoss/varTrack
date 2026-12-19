"""
app/pipeline/git_rules.py
─────────────────────────
Where a git datasource writes for a rule, and what makes such a rule refused.

The repository and the branch are the datasource's (config.cue); the rule chooses
the folder under base_path (destination_template). A rule is refused when it
loads, and the sink refuses again when it is opened, if it could write somewhere
it must not: the repository's root, a repository a rule reads (the two would
feed each other), a folder another git rule writes, or one folder for several
environments.
"""
from __future__ import annotations

import fnmatch
import re
import string
from typing import Any, Iterable
from urllib.parse import urlsplit

from app.pipeline import repo_scope
from app.pipeline.env_resolver import several_environments
from app.pipeline.sinks.key_formatter import path_segment, resolve_destination

MESSAGE = "varTrack: {rule} {env} from {source}"
_PLACEHOLDERS = ("env", "rule", "tenant", "source")
SCHEMES = ("https",)              # and "http" with insecure_skip_verify
_ANY = "any-environment"          # stands for the environments a rule takes from git
_BAD_REF = re.compile(r"[\x00-\x20~^:?*\[\\\x7f]|\.\.|@\{|//|^[-/.]|[/.]$|\.lock$|/\.")


# ── Paths and branches ───────────────────────────────────────────────────────

def inside(path: str, what: str) -> str:
    """*path* as a relative path of the repository: ValueError when it could leave the folder it is joined to, or
    is one git or a CI system reads (.git, .github, .gitlab-ci.yml …)."""
    if path.startswith("/") or "\\" in path or re.match(r"^[A-Za-z]:", path):
        raise ValueError(f"{what} {path!r} must be a relative path with forward slashes")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"{what} {path!r} must not have '..' in it")
    reserved = next((p for p in parts if p.lower().startswith(".git") or p.lower().startswith("git~")), None)
    if reserved:
        raise ValueError(f"{what} {path!r}: nothing is written under {reserved}")
    return "/".join(parts)


def folder_of(settings: Any, rule: dict, tenant_id: str, env: str) -> str:
    """The folder a sync of *env* writes: base_path and the rule's destination_template. Never the root."""
    template = str(rule.get("destination_template") or "")
    try:
        resolved = resolve_destination(template, tenant=path_segment(tenant_id), env=path_segment(env))
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"destination_template {template!r} may use {{env}} and {{tenant}} only") from None
    base = inside(str(settings.get("base_path", "")).strip("/"), "base_path")
    folder = "/".join(p for p in (base, inside(resolved, "destination_template").strip("/")) if p)
    if not folder:
        raise ValueError("a git rule writes a folder, never the repository's root: set base_path on the datasource "
                         "or destination_template on the rule")
    return folder


def branches_of(settings: Any, env: str) -> tuple[str, str]:
    """(the branch read, the branch committed to) for *env*."""
    branch = str(settings.get("branch", "")).replace("{env}", env)
    push = str(settings.get("push_branch", "") or "").replace("{env}", env) or branch
    for name in (branch, push):
        if not name or _BAD_REF.search(name):
            raise ValueError(f"not a branch name: {name!r}")
    return branch, push


def repository_of(url: str) -> tuple[str, str]:
    """(host, owner/repo) of a repository URL, without user, ".git" or case."""
    parts = urlsplit(url)
    path = parts.path.strip("/").removesuffix(".git")
    return parts.netloc.rsplit("@", 1)[-1].lower(), path.lower()


def url_problem(settings: Any) -> str:
    url = str(settings.get("url", ""))
    if not url:
        return "config.cue declares no url for this git datasource"
    parts = urlsplit(url)
    allowed = SCHEMES + (("http",) if settings.get("insecure_skip_verify") is True else ())
    if parts.scheme not in allowed:
        return (f"the git datasource's url must be https:// (plain http:// only with insecure_skip_verify), "
                f"not {parts.scheme or 'a local path'}")
    if "@" in parts.netloc:
        return "the git datasource's url must not hold a user name or a password: set its token"
    return ""


# ── The commit message ───────────────────────────────────────────────────────

def message_problem(template: str) -> str:
    try:
        fields = [(name, spec, conversion) for _, name, spec, conversion in string.Formatter().parse(template)
                  if name is not None]
    except ValueError as exc:
        return f"commit_message {template!r}: {exc}"
    for name, spec, conversion in fields:
        if name not in _PLACEHOLDERS or spec or conversion:
            return (f"commit_message {template!r} may use "
                    f"{', '.join('{%s}' % p for p in _PLACEHOLDERS)} and nothing else")
    return ""


def commit_message(settings: Any, *, rule: str, tenant_id: str, env: str, repo: str, commit_sha: str) -> str:
    """The message of the commit a sync of *env* makes: the datasource's line and body, then what it came from."""
    from app.ui import ledger

    source = ledger.repo_name(repo) if repo else "unknown"
    subject = str(settings.get("commit_message", "") or MESSAGE).format(
        env=env, rule=rule, tenant=tenant_id, source=f"{source}@{commit_sha[:7]}")
    body = str(settings.get("commit_body", "") or "")
    trailers = f"Vartrack-Source: {source}@{commit_sha}\nVartrack-Rule: {rule}\nVartrack-Tenant: {tenant_id}\n"
    return "\n\n".join(part for part in (subject, body, trailers) if part)


def rule_name(rule: dict) -> str:
    from app.pipeline.rule_layers import rule_name as identity

    return f"{rule.get('platform')}/{identity(rule)}"


# ── Why a rule is refused ────────────────────────────────────────────────────

def _named(rule: dict) -> set[str]:
    named = {str(v) for v in (rule.get("branch_map") or {}).values()}
    named.update(str(k) for k in (rule.get("file_path_map") or {}))
    return named


def _from_git(rule: dict) -> bool:
    return bool(rule.get("branch_as_env") or rule.get("pr_as_env") or rule.get("tag_as_env"))


def _places(settings: Any, rule: dict, envs: Iterable[str]) -> set[tuple]:
    tenant = str(rule.get("tenant_id") or next(iter(rule.get("tenants") or []), "default"))
    repository = repository_of(str(settings.get("url", "")))
    return {(repository, branches_of(settings, env)[1], folder_of(settings, rule, tenant, env)) for env in envs}


def _platform_host(bundle: dict, platform: str) -> str:
    for wrapper in bundle.get("platforms") or []:
        for kind, cfg in (wrapper or {}).items():
            if not isinstance(cfg, dict):
                continue
            if (f"{kind}-{cfg['tag']}" if cfg.get("tag") else kind) != platform:
                continue
            endpoint = str(cfg.get("endpoint") or ("https://github.com" if kind == "github" else ""))
            return urlsplit(endpoint).netloc.lower()
    return ""


def _reads(rule: dict, bundle: dict, repository: tuple[str, str], branches: Iterable[str]) -> bool:
    """Whether *rule* syncs a push to one of *branches* ("*" for {env}) of *repository*."""
    host, path = repository
    if _platform_host(bundle, str(rule.get("platform", ""))) != host:
        return False
    include, exclude = repo_scope.patterns(rule)
    covers = lambda names: any(fnmatch.fnmatchcase(path, str(p).lower()) for p in names)   # noqa: E731
    if not covers(include) or covers(exclude):
        return False
    if _from_git(rule):
        return True
    read = set(rule.get("branch_map") or {})
    if rule.get("file_path_map"):
        read.add(str(rule.get("branch") or "main"))
    return any(fnmatch.fnmatchcase(branch, pattern) for branch in read for pattern in branches)


def git_problem(rule: dict, *, settings: Any = None, siblings: Iterable[dict] = ()) -> str:
    """Why *rule*, of a git datasource, is refused, or "". *siblings* are rules loaded with it, besides config.cue's."""
    from app.pipeline import rule_layers
    from app.pipeline.sinks.settings import for_rule, kind_of

    datasource = str(rule.get("datasource") or "")
    if kind_of(datasource) != "git":
        return ""
    try:
        settings = settings or for_rule(rule, datasource)
    except Exception:
        return ""       # settings that cannot be read fail the sync with their own error

    if why := url_problem(settings):
        return why
    if not settings.has("token"):
        return "the git datasource has no token: it needs its own, one that may push to its repository"
    if why := message_problem(str(settings.get("commit_message", "") or MESSAGE)):
        return why
    repositories = rule.get("repositories") or []
    if len(repositories) != 1 or any(c in str(repositories[0]) for c in "*?["):
        return ("a git rule names exactly one repository in repositories, with no pattern: two sources would write "
                "one file (give the second its own rule and destination_template)")

    envs = sorted(_named(rule)) + ([_ANY] if _from_git(rule) else [])
    try:
        for env in envs or [_ANY]:
            folder_of(settings, rule, str(rule.get("tenant_id") or "default"), env)
            branches_of(settings, env)
    except ValueError as exc:
        return str(exc)
    written_to = str(settings.get("push_branch", "") or settings.get("branch", ""))
    if several_environments(rule) and "{env}" not in str(rule.get("destination_template") or "") + written_to:
        return ("the rule has several environments and they would all write one folder: put {env} in its "
                "destination_template, or in the datasource's branch (push_branch when it has one)")

    bundle = rule_layers._bundle()
    cues = rule_layers.cue_rules(bundle)
    mine = (rule.get("platform"), rule_layers.rule_name(rule))
    others = [r for r in [*cues, *siblings] if (r.get("platform"), rule_layers.rule_name(r)) != mine]

    repository = repository_of(str(settings.get("url", "")))
    ours = [str(settings.get(k, "") or "").replace("{env}", "*") for k in ("branch", "push_branch")]
    reader = next((r for r in [rule, *others] if _reads(r, bundle, repository, [b for b in ours if b])), None)
    if reader is not None:
        return (f"the git datasource writes a repository and branch that rule {rule_name(reader)} reads: "
                f"the two would feed each other")

    for other in others:
        if kind_of(str(other.get("datasource") or "")) != "git":
            continue
        try:
            theirs = for_rule(other, str(other.get("datasource")))
            shared = envs + sorted(_named(other))
            if _from_git(other) and _ANY not in shared:
                shared.append(_ANY)
            mine_envs = shared if _from_git(rule) else envs
            other_envs = shared if _from_git(other) else sorted(_named(other))
            if _places(settings, rule, mine_envs) & _places(theirs, other, other_envs):
                return f"rules {rule_name(rule)} and {rule_name(other)} write the same folder of the same branch"
        except (ValueError, AttributeError):
            continue        # the other rule's own refusal says what is wrong with it
    return ""
