"""
app/pipeline/oci_rules.py
─────────────────────────
Where an oci datasource writes for a rule, and what makes such a rule refused.

The registry, the repository and the tag are the datasource's (config.cue); the rule chooses the folder inside the
artifact (destination_template, under base_path). A rule is refused when it loads, and the sink refuses again when it is
opened, if it could write somewhere it must not: a repository that is not host/path, two environments sharing one tag,
a repository and tag another rule writes, or a tag that could be taken for an immutable one.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.pipeline.env_resolver import several_environments
from app.pipeline.sinks.key_formatter import path_segment, resolve_destination

DEFAULT_TAG = "{env}"
_ANY = "any-environment"          # stands for the environments a rule takes from git
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_IMMUTABLE = re.compile(r"-[0-9a-f]{12}$")                      # what "<tag>-<sha12>" ends in
_NAME = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*$")
_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]{1,5})?$")
_RESERVED = ("org.opencontainers.", "io.vartrack.")


# ── Paths ────────────────────────────────────────────────────────────────────

def inside(path: str, what: str) -> str:
    """*path* as a relative path inside the artifact: ValueError when it could leave the folder it is joined to."""
    if path.startswith("/") or "\\" in path or re.match(r"^[A-Za-z]:", path):
        raise ValueError(f"{what} {path!r} must be a relative path with forward slashes")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"{what} {path!r} must not have '..' in it")
    return "/".join(parts)


def folder_of(settings: Any, rule: dict, tenant_id: str, env: str) -> str:
    """The folder of the artifact a sync of *env* writes: base_path and the rule's destination_template. "" is the
    artifact's root."""
    template = str(rule.get("destination_template") or "")
    try:
        resolved = resolve_destination(template, tenant=path_segment(tenant_id), env=path_segment(env))
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"destination_template {template!r} may use {{env}} and {{tenant}} only") from None
    base = inside(str(settings.get("base_path", "") or "").strip("/"), "base_path")
    return "/".join(p for p in (base, inside(resolved, "destination_template").strip("/")) if p)


# ── Where the artifact goes ──────────────────────────────────────────────────

def _fill(template: str, tenant_id: str, env: str, what: str, *, lower: bool = False) -> str:
    env_part, tenant_part = path_segment(env), path_segment(tenant_id)
    if lower:
        env_part, tenant_part = env_part.lower(), tenant_part.lower()
    try:
        return template.format(env=env_part, tenant=tenant_part)
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"{what} {template!r} may use {{env}} and {{tenant}} only") from None


def repository_of(settings: Any, tenant_id: str, env: str) -> tuple[str, str]:
    """(registry, repository) a sync of *env* pushes to, from the datasource's repository."""
    written = str(settings.get("repository", "") or "")
    if why := _repository_shape(written):
        raise ValueError(why)
    resolved = _fill(written, tenant_id, env, "repository", lower=True)
    registry, _, name = resolved.partition("/")
    if not _HOST.match(registry) or not name or not _NAME.match(name):
        raise ValueError(f"repository {written!r} resolves to {resolved!r} for {env!r}, which is not registry/path "
                         "(lower-case letters, digits and . _ - in the path)")
    return registry, name


def tag_of(settings: Any, tenant_id: str, env: str) -> str:
    """The moving tag a sync of *env* gives the artifact."""
    template = str(settings.get("tag_template", "") or DEFAULT_TAG)
    tag = _fill(template, tenant_id, env, "tag_template")
    if not _TAG.match(tag):
        raise ValueError(f"tag_template {template!r} gives {tag!r} for {env!r}, which is not a tag (letters, digits and "
                         "_ . - ; at most 128 characters, not starting with . or -)")
    if _IMMUTABLE.search(tag):
        raise ValueError(f"tag_template {template!r} gives {tag!r}, which ends like an immutable tag (-<12 hex>): "
                         "change it so that the two cannot meet")
    return tag


def immutable_tag(tag: str, commit_sha: str) -> str:
    return f"{tag}-{commit_sha[:12].lower()}"


def annotations_of(settings: Any) -> dict[str, str]:
    """The operator's own annotations; ValueError for a name that is varTrack's."""
    given = dict(settings.raw("annotations") or {})
    for name in given:
        if name.startswith(_RESERVED):
            raise ValueError(f"annotation {name!r}: names starting with org.opencontainers. or io.vartrack. are "
                             "varTrack's")
    return {str(k): str(v) for k, v in given.items()}


def place_of(settings: Any, tenant_id: str, env: str) -> str:
    """registry/repository:tag, the place a sync of *env* writes; what a tenant's destinations name."""
    registry, name = repository_of(settings, tenant_id, env)
    return f"{registry}/{name}:{tag_of(settings, tenant_id, env)}"


def rule_name(rule: dict) -> str:
    from app.pipeline.rule_layers import rule_name as identity

    return f"{rule.get('platform')}/{identity(rule)}"


# ── Why a rule is refused ────────────────────────────────────────────────────

def _repository_shape(written: str) -> str:
    """Why *written* (a datasource's repository) is not registry/path, or ""."""
    if "://" in written:
        scheme = written.split("://", 1)[0]
        return (f"repository {written!r} has a scheme: write it without {scheme}:// (a registry that speaks plain "
                "http:// needs insecure: true on the datasource, and still no scheme)")
    if "@" in written:
        return f"repository {written!r} has user info in it: set username and password on the datasource instead"
    registry, slash, name = written.partition("/")
    if not slash or not name:
        return f"repository {written!r} must be registry/path, such as ghcr.io/acme/config"
    if "{" not in registry and "." not in registry and ":" not in registry and registry != "localhost":
        return (f"repository {written!r} must start with the registry's host (ghcr.io/acme/config): "
                f"{registry!r} is not one")
    return ""


def _named(rule: dict) -> set[str]:
    named = {str(v) for v in (rule.get("branch_map") or {}).values()}
    named.update(str(k) for k in (rule.get("file_path_map") or {}))
    return named


def _from_git(rule: dict) -> bool:
    return bool(rule.get("branch_as_env") or rule.get("pr_as_env") or rule.get("tag_as_env"))


def _places(settings: Any, rule: dict, envs: Iterable[str]) -> set[str]:
    tenant = str(rule.get("tenant_id") or next(iter(rule.get("tenants") or []), "default"))
    return {place_of(settings, tenant, env) for env in envs}


def oci_problem(rule: dict, *, settings: Any = None, siblings: Iterable[dict] = ()) -> str:
    """Why *rule*, of an oci datasource, is refused, or "". *siblings* are rules loaded with it, besides config.cue's."""
    from app.pipeline import rule_layers
    from app.pipeline.sinks.settings import for_rule, kind_of

    datasource = str(rule.get("datasource") or "")
    if kind_of(datasource) != "oci":
        return ""
    try:
        settings = settings or for_rule(rule, datasource)
    except Exception:
        return ""       # settings that cannot be read fail the sync with their own error

    if why := _repository_shape(str(settings.get("repository", "") or "")):
        return why
    if settings.has("username") and not settings.has("password"):
        return "the oci datasource has a username and no password: set password (a token works too)"
    try:
        annotations_of(settings)
    except ValueError as exc:
        return str(exc)

    envs = sorted(_named(rule)) + ([_ANY] if _from_git(rule) else [])
    try:
        for env in envs or [_ANY]:
            tenant = str(rule.get("tenant_id") or "default")
            repository_of(settings, tenant, env)
            tag_of(settings, tenant, env)
            folder_of(settings, rule, tenant, env)
    except ValueError as exc:
        return str(exc)
    written = str(settings.get("repository", "") or "") + str(settings.get("tag_template", "") or DEFAULT_TAG)
    if several_environments(rule) and "{env}" not in written:
        return ("the rule has several environments and they would all write one tag: put {env} in the datasource's "
                "repository or tag_template (tag_template is {env} when left out)")

    mine = (rule.get("platform"), rule_layers.rule_name(rule))
    others = [r for r in [*rule_layers.cue_rules(rule_layers._bundle()), *siblings]
              if (r.get("platform"), rule_layers.rule_name(r)) != mine]
    for other in others:
        if kind_of(str(other.get("datasource") or "")) != "oci":
            continue
        try:
            theirs = for_rule(other, str(other.get("datasource")))
            shared = envs + sorted(_named(other))
            if _from_git(other) and _ANY not in shared:
                shared.append(_ANY)
            mine_envs = shared if _from_git(rule) else envs
            other_envs = shared if _from_git(other) else sorted(_named(other))
            if clash := _places(settings, rule, mine_envs) & _places(theirs, other, other_envs):
                return f"rules {rule_name(rule)} and {rule_name(other)} both write {sorted(clash)[0]}"
        except (ValueError, AttributeError):
            continue        # the other rule's own refusal says what is wrong with it
    return ""
